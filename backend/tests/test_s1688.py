"""1688货源模块测试：AOP 签名固定向量、契约调用(mock 拦截 requests)、货源绑定 CRUD、
多货源比价择优、dropship 自动采购触发条件与金额阈值、六状态状态机合法性（非法跳转拒绝）、
中转仓入库数量守恒、轮询推进、断货/涨价预警、配置与鉴权。
运行：cd backend && python -m unittest tests.test_s1688 -v
"""
import os, json, time, unittest
from unittest.mock import patch, MagicMock

os.environ["ERP_DB"] = "/tmp/erp_test_s1688.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_s1688.db"):
    os.remove("/tmp/erp_test_s1688.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.adapters.ali1688 import (Ali1688Client, aop_signature, GATEWAY,  # noqa: E402
                                  _MOCK_ORDERS, TRADE_STATUS_TEXT)
from app.modules import s1688 as m  # noqa: E402

CREDS = {"app_key": "appkey123", "app_secret": "secret456", "access_token": "tok"}


def _wh_invariant():
    """守恒断言：每个 (product, 分区) 的流水累计 == 当前账面数量。"""
    sums = {}
    for r in q("SELECT product_id, qc_status, COALESCE(SUM(delta),0) s FROM s1688_wh_logs "
               "GROUP BY product_id, qc_status"):
        sums[(r["product_id"], r["qc_status"])] = r["s"]
    stock = {}
    for r in q("SELECT product_id, qc_status, qty FROM s1688_transit_wh"):
        stock[(r["product_id"], r["qc_status"])] = r["qty"]
    for key in set(sums) | set(stock):
        if sums.get(key, 0) != stock.get(key, 0):
            return False, key, sums.get(key, 0), stock.get(key, 0)
    return True, None, None, None


class TestS1688(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    # ---------- A. 适配器：签名 / mock / 契约 ----------

    def test_01_aop_signature_fixed_vectors(self):
        """固定输入 → 固定 HMAC-SHA1 十六进制大写签名。"""
        params = {"access_token": "tok", "keywords": "数据线", "pageNo": "1",
                  "pageSize": "20", "_aop_timestamp": "1760000000000"}
        path = "param2/1/com.alibaba.product/alibaba.product.productList/appkey123"
        self.assertEqual(aop_signature(path, params, "secret456"),
                         "37E6135A689933B82A5DE3D4AFEDA249965CEB75")
        # 换密钥必然不同
        self.assertEqual(aop_signature(path, params, "othersecret"),
                         "1BD7A52465E24667F60CBA992168366DE774D52A")
        # None 值与 _aop_signature 自身不参与签名
        self.assertEqual(aop_signature(path, {**params, "empty": None, "_aop_signature": "X"},
                                       "secret456"),
                         "37E6135A689933B82A5DE3D4AFEDA249965CEB75")
        self.assertEqual(
            aop_signature("param2/1/com.alibaba.trade/alibaba.trade.getBuyerView/appkey123",
                          {"offerId": "654321", "_aop_timestamp": "1760000000000",
                           "access_token": "tok"}, "secret456"),
            "D6A668E4CCD0564ADE55C23520938FB673D575D2")
        sig = aop_signature(path, params, "secret456")
        self.assertEqual(len(sig), 40)          # SHA1 = 40 hex
        self.assertEqual(sig, sig.upper())      # 1688 要求大写

    def test_02_mock_search_detail_deterministic(self):
        """无凭证 → mock 模式；搜索/详情确定性且含 SKU 规格、价格阶梯、起订量。"""
        c = Ali1688Client({})
        self.assertTrue(c.is_mock)
        self.assertFalse(Ali1688Client(CREDS).is_mock)
        rows = c.search_product("蓝牙耳机")
        self.assertTrue(rows)
        self.assertEqual(rows, c.search_product("蓝牙耳机"))       # 同关键词同结果
        for r in rows:
            self.assertTrue(r["offerId"].isdigit())
            self.assertGreater(r["price"], 0)
            self.assertIn(r["moq"], (2, 10, 50))
        d = c.get_product_detail(rows[0]["offerId"])
        self.assertEqual(d, c.get_product_detail(rows[0]["offerId"]))
        self.assertEqual(len(d["priceRanges"]), 3)
        # 阶梯价：量大价优、起始量为起订量
        self.assertEqual(d["priceRanges"][0]["beginQuantity"], d["moq"])
        self.assertGreater(d["priceRanges"][0]["price"], d["priceRanges"][2]["price"])
        self.assertTrue(d["skus"] and all(s["skuId"] for s in d["skus"]))
        self.assertFalse(d["offline"])

    def test_03_contract_call_url_and_signature(self):
        """契约测试：mock 拦截 requests，断言网关 URL 结构与 _aop_signature 可复算。"""
        c = Ali1688Client(CREDS)
        with patch("app.adapters.ali1688.requests") as rq:
            resp = MagicMock()
            resp.json.return_value = {"result": {"productList": [
                {"productID": 123456, "subject": "Type-C 数据线", "referencePrice": "3.5",
                 "minOrderQuantity": 10, "companyName": "厂A", "saleQuantity": 888}]}}
            rq.post.return_value = resp
            rows = c.search_product("数据线", page=1, page_size=20)
            url = rq.post.call_args[0][0]
            data = rq.post.call_args[1]["data"]
        self.assertEqual(
            url, GATEWAY + "/param2/1/com.alibaba.product/alibaba.product.productList/appkey123")
        self.assertEqual(data["keywords"], "数据线")
        self.assertEqual(data["access_token"], "tok")
        self.assertIn("_aop_timestamp", data)
        expect = aop_signature("param2/1/com.alibaba.product/alibaba.product.productList/appkey123",
                               {k: v for k, v in data.items() if k != "_aop_signature"},
                               "secret456")
        self.assertEqual(data["_aop_signature"], expect)          # 提交的签名可独立复算
        self.assertEqual(rows[0]["offerId"], "123456")
        self.assertEqual(rows[0]["price"], 3.5)
        self.assertEqual(rows[0]["moq"], 10)
        # 下单契约：fastCreateOrder + addressParam/cargoParamList JSON 序列化
        with patch("app.adapters.ali1688.requests") as rq:
            resp = MagicMock()
            resp.json.return_value = {"result": {"orderId": 987654, "totalSuccessAmount": "35.0"}}
            rq.post.return_value = resp
            r = c.create_order("123456", "sku-1", 10, m.TRANSIT_WH_ADDRESS)
            url = rq.post.call_args[0][0]
            data = rq.post.call_args[1]["data"]
        self.assertTrue(url.endswith("/com.alibaba.trade/alibaba.trade.fastCreateOrder/appkey123"))
        cargo = json.loads(data["cargoParamList"])
        self.assertEqual(cargo[0], {"offerId": "123456", "specId": "sku-1", "quantity": 10})
        self.assertEqual(json.loads(data["addressParam"])["cityText"], "深圳市")
        self.assertEqual(r, {"orderId": "987654", "totalAmount": 35.0, "postFee": 0.0})
        # 订单状态契约：getBuyerView 状态与物流单号映射
        with patch("app.adapters.ali1688.requests") as rq:
            resp = MagicMock()
            resp.json.return_value = {"result": {
                "baseInfo": {"status": "waitbuyerreceive"},
                "nativeLogistics": {"logisticsItems": [{"logisticsBillNo": "YT5566"}]}}}
            rq.post.return_value = resp
            st = c.get_order_status("987654")
        self.assertEqual((st["status"], st["logisticsNo"], st["statusText"]),
                         ("waitbuyerreceive", "YT5566", "已发货"))

    def test_04_api_error_raises(self):
        c = Ali1688Client(CREDS)
        with patch("app.adapters.ali1688.requests") as rq:
            resp = MagicMock()
            resp.json.return_value = {"error_code": "401", "error_message": "Invalid signature"}
            rq.post.return_value = resp
            with self.assertRaises(RuntimeError) as ctx:
                c.get_product_detail("1")
        self.assertIn("Invalid signature", str(ctx.exception))
        self.assertEqual(TRADE_STATUS_TEXT["waitsellersend"], "待发货")

    # ---------- B. 货源绑定 CRUD / 比价 ----------

    def test_05_links_crud(self):
        # 绑定（显式给成本/起订量）
        r = self.c.post("/api/s1688/links/bind", json={
            "sku": "SKU-T002", "offer_id": "778899001122", "supplier": "测试供应商",
            "cost": 30, "moq": 5}).get_json()
        self.assertTrue(r["ok"])
        lid = r["id"]
        row = q("SELECT * FROM s1688_supply_links WHERE id=?", (lid,), one=True)
        self.assertEqual((row["cost"], row["moq"], row["enabled"]), (30, 5, 1))
        # 留空成本 → 自动取 1688（mock）报价补全
        r2 = self.c.post("/api/s1688/links/bind", json={
            "sku": "SKU-B302", "offer_id": "778899003344"}).get_json()
        self.assertTrue(r2["ok"])
        row2 = q("SELECT * FROM s1688_supply_links WHERE id=?", (r2["id"],), one=True)
        self.assertGreater(row2["cost"], 0)
        self.assertTrue(row2["supplier"])
        # 异常分支：重复绑定 / SKU 不存在 / 缺 offer_id / 非法成本
        self.assertEqual(self.c.post("/api/s1688/links/bind", json={
            "sku": "SKU-T002", "offer_id": "778899001122"}).status_code, 400)
        self.assertEqual(self.c.post("/api/s1688/links/bind", json={
            "sku": "SKU-NOPE", "offer_id": "1"}).status_code, 400)
        self.assertEqual(self.c.post("/api/s1688/links/bind", json={
            "sku": "SKU-T002"}).status_code, 400)
        self.assertEqual(self.c.post("/api/s1688/links/bind", json={
            "sku": "SKU-H102", "offer_id": "9", "cost": -1, "supplier": "x"}).status_code, 400)
        # 设主推 → 同 SKU 唯一
        self.assertTrue(self.c.post(f"/api/s1688/links/{lid}/primary").get_json()["ok"])
        self.assertEqual(q("SELECT COUNT(*) n FROM s1688_supply_links "
                           "WHERE product_id=(SELECT id FROM products WHERE sku='SKU-T002') "
                           "AND is_primary=1", one=True)["n"], 1)
        # 解绑（幂等）
        self.assertTrue(self.c.post(f"/api/s1688/links/{r2['id']}/unbind").get_json()["ok"])
        self.assertTrue(self.c.post(f"/api/s1688/links/{r2['id']}/unbind").get_json()["ok"])
        self.assertEqual(q("SELECT enabled FROM s1688_supply_links WHERE id=?",
                           (r2["id"],), one=True)["enabled"], 0)
        self.assertEqual(self.c.post("/api/s1688/links/99999/unbind").status_code, 404)
        # 列表含比价得分与毛利
        d = self.c.get("/api/s1688/links").get_json()
        t2 = next(l for l in d["rows"] if l["id"] == lid)
        self.assertEqual(t2["score"], m.link_score(30, 5))
        self.assertIn("margin_pct", t2)

    def test_06_compare_price_moq_tradeoff(self):
        """比价：更便宜但高起订的货源要输给略贵低起订的货源（资金占压折算）。"""
        self.assertLess(m.link_score(11, 2), m.link_score(10, 500))
        # seed 演示数据：SKU-T001 双货源（12.96/起订2 主推 vs 11.88/起订50）
        pid = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)["id"]
        d = self.c.get(f"/api/s1688/compare?product_id={pid}").get_json()
        g = d["rows"][0]
        self.assertEqual(g["n"], 2)
        chosen = [s for s in g["sources"] if s["chosen"]]
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0]["is_primary"], 1)          # 主推优先
        # 取消主推后按得分择优：低得分胜出
        x("UPDATE s1688_supply_links SET is_primary=0 WHERE product_id=?", (pid,))
        best = m.best_link(pid)
        scores = {l["id"]: m.link_score(l["cost"], l["moq"])
                  for l in q("SELECT * FROM s1688_supply_links WHERE product_id=? AND enabled=1", (pid,))}
        self.assertEqual(best["id"], min(scores, key=scores.get))
        # 下架货源永不入选
        x("UPDATE s1688_supply_links SET status='OFFSHELF' WHERE id=?", (best["id"],))
        best2 = m.best_link(pid)
        self.assertNotEqual(best2["id"], best["id"])
        x("UPDATE s1688_supply_links SET status='NORMAL', is_primary=1 WHERE id=?", (best["id"],))

    # ---------- C. 自动采购触发 / 阈值 ----------

    def test_07_scan_only_dropship_shops(self):
        cb = q("SELECT id FROM shops WHERE code='CB1688'", one=True)["id"]
        tb = q("SELECT id FROM shops WHERE code='TB01'", one=True)["id"]
        p1 = q("SELECT * FROM products WHERE sku='SKU-T001'", one=True)
        ph = q("SELECT * FROM products WHERE sku='SKU-H102'", one=True)   # 无货源绑定
        # dropship 店铺 AUDITED 订单：linked SKU 生成流转单，unlinked SKU 写去重告警
        o1 = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                  status,created_at,audited_at) VALUES(?,?,?,?,?,?,?,'AUDITED',?,?)""",
               (cb, "CB-S1688-001", "海外买家A", "Alice", "US CA 90001", "海外",
                p1["price"], now(), now()))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,?)",
          (o1, p1["id"], p1["price"]))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,2,?)",
          (o1, ph["id"], ph["price"]))
        # 非 dropship 店铺同样的 AUDITED 订单：必须被忽略
        o2 = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                  status,created_at,audited_at) VALUES(?,?,?,?,?,?,?,'AUDITED',?,?)""",
               (tb, "TB-S1688-001", "国内买家", "张三", "上海市浦东新区1号", "华东",
                p1["price"], now(), now()))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,?)",
          (o2, p1["id"], p1["price"]))
        created, ordered = m.scan_new_orders()
        self.assertEqual(created, 1)                          # 只有 dropship 店的 linked 明细
        self.assertEqual(q("SELECT COUNT(*) n FROM s1688_purchase_flow WHERE order_id=?",
                           (o2,), one=True)["n"], 0)          # 非 dropship 店不转采购
        f = q("SELECT * FROM s1688_purchase_flow WHERE order_id=?", (o1,), one=True)
        self.assertIsNotNone(f)
        self.assertEqual(f["qty"], 2)                         # qty=1 但起订量 2 → 按起订量采购
        self.assertEqual(f["status"], "ORDERED")              # 默认阈值 2000 内自动下单
        self.assertTrue(f["ali_order_id"].startswith("MO"))   # mock 模拟单号
        # 无货源明细 → HIGH 告警且去重
        n1 = q("SELECT COUNT(*) n FROM alerts WHERE atype='s1688_nolink' AND status='OPEN'",
               one=True)["n"]
        self.assertGreaterEqual(n1, 1)
        m.scan_new_orders()                                   # 重扫：订单已转不重复建单
        self.assertEqual(q("SELECT COUNT(*) n FROM s1688_purchase_flow WHERE order_id=?",
                           (o1,), one=True)["n"], 1)
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='s1688_nolink' AND status='OPEN'",
                           one=True)["n"], n1)                # 告警不重复

    def test_08_amount_threshold(self):
        """阈值内自动下单(ORDERED)，超阈值留 PENDING 待人工。"""
        self.assertTrue(self.c.post("/api/s1688/config",
                                    json={"auto_order_limit": 50}).get_json()["ok"])
        cb = q("SELECT id FROM shops WHERE code='CB1688'", one=True)["id"]
        p = q("SELECT * FROM products WHERE sku='SKU-T002'", one=True)   # test_05 绑定 cost=30/moq=5
        small = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                     status,created_at,audited_at) VALUES(?,?,?,?,?,?,?,'AUDITED',?,?)""",
                  (cb, "CB-S1688-SMALL", "买家B", "Bob", "US NY 10001", "海外", 129, now(), now()))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,?)",
          (small, p["id"], p["price"]))                       # buy_qty=max(1,5)=5 → 150 > 50? 超了！
        big = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                   status,created_at,audited_at) VALUES(?,?,?,?,?,?,?,'AUDITED',?,?)""",
                (cb, "CB-S1688-BIG", "买家C", "Carl", "US TX 73301", "海外", 1290, now(), now()))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,20,?)",
          (big, p["id"], p["price"]))                         # 20×30=600 > 50 → PENDING
        # 提高阈值前先扫：两单都超 50 → 全部 PENDING
        m.scan_new_orders()
        f_small = q("SELECT * FROM s1688_purchase_flow WHERE order_id=?", (small,), one=True)
        f_big = q("SELECT * FROM s1688_purchase_flow WHERE order_id=?", (big,), one=True)
        self.assertEqual((f_small["status"], f_big["status"]), ("PENDING", "PENDING"))
        self.assertEqual((f_small["auto"], f_big["auto"]), (0, 0))
        self.assertIsNone(f_small["ali_order_id"])
        # 阈值调到 200：新订单 150 ≤ 200 自动下单，600 仍 PENDING
        self.c.post("/api/s1688/config", json={"auto_order_limit": 200})
        small2 = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                      status,created_at,audited_at) VALUES(?,?,?,?,?,?,?,'AUDITED',?,?)""",
                   (cb, "CB-S1688-SMALL2", "买家D", "Dan", "US WA 98101", "海外", 129, now(), now()))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,?)",
          (small2, p["id"], p["price"]))
        big2 = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                    status,created_at,audited_at) VALUES(?,?,?,?,?,?,?,'AUDITED',?,?)""",
                 (cb, "CB-S1688-BIG2", "买家E", "Eve", "US FL 33101", "海外", 2580, now(), now()))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,20,?)",
          (big2, p["id"], p["price"]))
        m.scan_new_orders()
        f_s2 = q("SELECT * FROM s1688_purchase_flow WHERE order_id=?", (small2,), one=True)
        f_b2 = q("SELECT * FROM s1688_purchase_flow WHERE order_id=?", (big2,), one=True)
        self.assertEqual(f_s2["status"], "ORDERED")
        self.assertEqual(f_s2["amount"], 150.0)
        self.assertTrue(f_s2["ali_order_id"].startswith("MO"))
        self.assertEqual(f_b2["status"], "PENDING")

    # ---------- D. 状态机 / 中转仓守恒 ----------

    def test_09_state_machine_legality(self):
        p = q("SELECT * FROM products WHERE sku='SKU-B302'", one=True)
        link = q("SELECT * FROM s1688_supply_links WHERE product_id=?", (p["id"],), one=True)
        fid = x("""INSERT INTO s1688_purchase_flow(order_id,platform_no,product_id,link_id,offer_id,
                   sku_id,supplier,qty,unit_cost,amount,status,created_at)
                   VALUES(NULL,'CB-SM-001',?,?,?,?,?,4,?,?,'PENDING',?)""",
                (p["id"], link["id"], link["offer_id"], link["sku_id"], link["supplier"],
                 link["cost"], round(link["cost"] * 4, 2), now()))
        # 非法跳转：PENDING → QC_DONE 拒绝
        r = self.c.post(f"/api/s1688/flows/{fid}/advance", json={"to": "QC_DONE"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("非法跳转", r.get_json()["msg"])
        self.assertEqual(q("SELECT status FROM s1688_purchase_flow WHERE id=?",
                           (fid,), one=True)["status"], "PENDING")
        # 合法链：逐步推进并断言每步副作用
        r = self.c.post(f"/api/s1688/flows/{fid}/advance").get_json()
        self.assertEqual(r["status"], "ORDERED")
        self.assertTrue(r["flow"]["ali_order_id"].startswith("MO"))    # 下单副作用
        r = self.c.post(f"/api/s1688/flows/{fid}/advance",
                        json={"tracking": "YT-SM-0001"}).get_json()
        self.assertEqual(r["status"], "CN_TRANSIT")
        self.assertEqual(r["flow"]["cn_tracking_no"], "YT-SM-0001")
        before = q("""SELECT COALESCE(SUM(qty),0) v FROM s1688_transit_wh
                      WHERE product_id=? AND qc_status='PENDING'""", (p["id"],), one=True)["v"]
        r = self.c.post(f"/api/s1688/flows/{fid}/advance").get_json()
        self.assertEqual(r["status"], "ARRIVED_TRANSIT")
        self.assertEqual(q("""SELECT qty FROM s1688_transit_wh WHERE product_id=? AND qc_status='PENDING'""",
                           (p["id"],), one=True)["qty"], before + 4)   # 到货入待检区
        r = self.c.post(f"/api/s1688/flows/{fid}/advance").get_json()
        self.assertEqual(r["status"], "QC_DONE")
        self.assertEqual(q("""SELECT qty FROM s1688_transit_wh WHERE product_id=? AND qc_status='PASSED'""",
                           (p["id"],), one=True)["qty"], 4)            # 质检转合格区
        r = self.c.post(f"/api/s1688/flows/{fid}/advance").get_json()
        self.assertEqual(r["status"], "OUTBOUND")
        self.assertEqual(q("""SELECT qty FROM s1688_transit_wh WHERE product_id=? AND qc_status='PASSED'""",
                           (p["id"],), one=True)["qty"], 0)            # 国际发货扣减
        # 终态不可再推进
        r = self.c.post(f"/api/s1688/flows/{fid}/advance")
        self.assertEqual(r.status_code, 400)
        self.assertIn("终态", r.get_json()["msg"])
        # 全部时间戳已落
        f = q("SELECT * FROM s1688_purchase_flow WHERE id=?", (fid,), one=True)
        for col in ("ordered_at", "transit_at", "arrived_at", "qc_at", "outbound_at"):
            self.assertIsNotNone(f[col], col)
        self.assertEqual(self.c.post("/api/s1688/flows/99999/advance").status_code, 404)

    def test_10_transit_wh_conservation(self):
        """守恒：所有分区账面数量 == 流水累计；QC 转移净额为零。"""
        ok, key, s, st = _wh_invariant()
        self.assertTrue(ok, f"守恒被破坏 {key}: 流水累计 {s} != 账面 {st}")
        # 质检转移（PENDING→PASSED）在流水里净额为 0（不凭空产生库存）
        p = q("SELECT id FROM products WHERE sku='SKU-B302'", one=True)["id"]
        moved = q("""SELECT COALESCE(SUM(delta),0) v FROM s1688_wh_logs
                     WHERE product_id=? AND ref LIKE '%质检%'""", (p,), one=True)["v"]
        self.assertEqual(moved, 0)
        # 该 SKU 完整闭环后：入 4、出 4，账面归零
        total = q("SELECT COALESCE(SUM(qty),0) v FROM s1688_transit_wh WHERE product_id=?",
                  (p,), one=True)["v"]
        self.assertEqual(total, 0)

    def test_11_qc_preconditions_reject(self):
        """前置条件：无到货不能质检；合格区不足不能国际发货（防止负库存）。"""
        p = q("SELECT * FROM products WHERE sku='SKU-H101'", one=True)
        link = q("SELECT * FROM s1688_supply_links WHERE product_id=?", (p["id"],), one=True)
        fid = x("""INSERT INTO s1688_purchase_flow(order_id,platform_no,product_id,link_id,offer_id,
                   sku_id,supplier,qty,unit_cost,amount,status,created_at)
                   VALUES(NULL,'CB-QC-001',?,?,?,?,?,99,?,?,'ARRIVED_TRANSIT',?)""",
                (p["id"], link["id"], link["offer_id"], link["sku_id"], link["supplier"],
                 link["cost"], round(link["cost"] * 99, 2), now()))
        r = self.c.post(f"/api/s1688/flows/{fid}/advance")   # → QC_DONE 需待检≥99
        self.assertEqual(r.status_code, 400)
        self.assertIn("待检数量不足", r.get_json()["msg"])
        x("UPDATE s1688_purchase_flow SET status='QC_DONE' WHERE id=?", (fid,))
        r = self.c.post(f"/api/s1688/flows/{fid}/advance")   # → OUTBOUND 需合格区≥99
        self.assertEqual(r.status_code, 400)
        self.assertIn("合格区数量不足", r.get_json()["msg"])
        ok, *_ = _wh_invariant()                              # 被拒操作不得破坏守恒
        self.assertTrue(ok)
        x("DELETE FROM s1688_purchase_flow WHERE id=?", (fid,))

    def test_12_poll_job_advances(self):
        """轮询任务：mock 订单状态时间推进 → 已发货取单号 → 签收入中转仓 → 质检后自动国际发货。"""
        f = q("SELECT * FROM s1688_purchase_flow WHERE platform_no='CB-S1688-SMALL2'", one=True)
        self.assertEqual(f["status"], "ORDERED")
        _MOCK_ORDERS[f["ali_order_id"]]["created"] -= 999     # 快进：早已签收
        m.poll_flows()
        f2 = q("SELECT * FROM s1688_purchase_flow WHERE id=?", (f["id"],), one=True)
        self.assertEqual(f2["status"], "CN_TRANSIT")
        self.assertTrue(f2["cn_tracking_no"].startswith("YT"))  # 轮询取到国内快递单号
        before = q("""SELECT COALESCE(SUM(qty),0) v FROM s1688_transit_wh
                      WHERE product_id=? AND qc_status='PENDING'""",
                   (f["product_id"],), one=True)["v"]
        m.poll_flows()
        f3 = q("SELECT * FROM s1688_purchase_flow WHERE id=?", (f["id"],), one=True)
        self.assertEqual(f3["status"], "ARRIVED_TRANSIT")     # 签收 → 到达中转仓
        self.assertEqual(q("""SELECT qty FROM s1688_transit_wh WHERE product_id=? AND qc_status='PENDING'""",
                           (f["product_id"],), one=True)["qty"], before + f["qty"])
        # 人工质检通过后，轮询自动标记国际发货
        r = self.c.post(f"/api/s1688/flows/{f['id']}/advance").get_json()
        self.assertEqual(r["status"], "QC_DONE")
        m.poll_flows()
        self.assertEqual(q("SELECT status FROM s1688_purchase_flow WHERE id=?",
                           (f["id"],), one=True)["status"], "OUTBOUND")
        ok, *_ = _wh_invariant()
        self.assertTrue(ok)

    # ---------- E. 断货/涨价预警 ----------

    def test_13_supply_alerts(self):
        link = q("""SELECT l.* FROM s1688_supply_links l
                    JOIN products p ON p.id=l.product_id
                    WHERE p.sku='SKU-D201' AND l.enabled=1""", one=True)
        base = dict(offline=False, price=link["cost"])
        # 正常：无告警且状态 NORMAL
        self.assertEqual(m._evaluate_link(link, base), 0)
        # 涨价 20% > 阈值 10% → PRICE_UP + MED 告警
        n0 = q("SELECT COUNT(*) n FROM alerts WHERE atype='s1688_supply'", one=True)["n"]
        up_price = round(link["cost"] * 1.2, 2)
        self.assertEqual(m._evaluate_link(link, dict(offline=False, price=up_price),
                                          warn_pct=10), 1)
        link = q("SELECT * FROM s1688_supply_links WHERE id=?", (link["id"],), one=True)
        self.assertEqual(link["status"], "PRICE_UP")
        self.assertEqual(link["last_price"], up_price)
        a = q("SELECT * FROM alerts WHERE atype='s1688_supply' ORDER BY id DESC", one=True)
        self.assertIn("涨价", a["title"])
        # 同状态不重复告警
        self.assertEqual(m._evaluate_link(link, dict(offline=False, price=up_price)), 0)
        # 下架 → OFFSHELF + HIGH 告警，且择优自动避开
        self.assertEqual(m._evaluate_link(link, dict(offline=True, price=up_price)), 1)
        link = q("SELECT * FROM s1688_supply_links WHERE id=?", (link["id"],), one=True)
        self.assertEqual(link["status"], "OFFSHELF")
        a = q("SELECT * FROM alerts WHERE atype='s1688_supply' ORDER BY id DESC", one=True)
        self.assertEqual(a["level"], "HIGH")
        self.assertIn("下架", a["title"])
        self.assertIsNone(m.best_link(link["product_id"]))    # 唯一货源下架 → 无可用货源
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='s1688_supply'",
                           one=True)["n"], n0 + 2)
        # 价格回落 → 自动恢复 NORMAL
        self.assertEqual(m._evaluate_link(link, dict(offline=False, price=link["cost"])), 0)
        self.assertEqual(q("SELECT status FROM s1688_supply_links WHERE id=?",
                           (link["id"],), one=True)["status"], "NORMAL")
        # check_supply 全量巡检可跑（关掉 mock 波动保证确定性）
        self.c.post("/api/s1688/config", json={"mock_flux": False})
        m.check_supply()
        self.assertIsNotNone(q("SELECT checked_at FROM s1688_supply_links WHERE id=?",
                               (link["id"],), one=True)["checked_at"])

    # ---------- F. 面板 / 配置 / 鉴权 / 幂等 ----------

    def test_14_board_stats_and_flow_exception(self):
        b = self.c.get("/api/s1688/board").get_json()
        self.assertEqual(b["states"], m.STATES)
        self.assertEqual(len(b["lanes"]), 6)
        by = {l["status"]: l for l in b["lanes"]}
        self.assertGreaterEqual(by["OUTBOUND"]["count"], 2)   # test_09 / test_12 的闭环单
        s = self.c.get("/api/s1688/stats").get_json()
        self.assertTrue(s["mock"])
        self.assertEqual(sum(s["by_state"].values()),
                         q("SELECT COUNT(*) n FROM s1688_purchase_flow", one=True)["n"])
        self.assertGreaterEqual(s["dropship_shops"], 1)
        # 异常登记：写原因 + MED 告警，不改状态
        f = q("SELECT * FROM s1688_purchase_flow WHERE status='PENDING' ORDER BY id DESC", one=True)
        r = self.c.post(f"/api/s1688/flows/{f['id']}/exception",
                        json={"reason": "供应商缺货，等补货"}).get_json()
        self.assertTrue(r["ok"])
        f2 = q("SELECT * FROM s1688_purchase_flow WHERE id=?", (f["id"],), one=True)
        self.assertEqual(f2["exception"], "供应商缺货，等补货")
        self.assertEqual(f2["status"], f["status"])
        self.assertTrue(q("SELECT id FROM alerts WHERE atype='s1688_flow' ORDER BY id DESC", one=True))
        self.assertEqual(self.c.post(f"/api/s1688/flows/{f['id']}/exception",
                                     json={}).status_code, 400)

    def test_15_config_auth_seed_meta(self):
        # 配置校验
        self.assertEqual(self.c.post("/api/s1688/config",
                                     json={"auto_order_limit": "abc"}).status_code, 400)
        self.assertEqual(self.c.post("/api/s1688/config",
                                     json={"auto_order_limit": -5}).status_code, 400)
        self.assertEqual(self.c.post("/api/s1688/config",
                                     json={"price_up_warn_pct": 999}).status_code, 400)
        r = self.c.post("/api/s1688/config",
                        json={"auto_order_limit": 3000, "price_up_warn_pct": 15,
                              "auto_scan": False}).get_json()
        self.assertTrue(r["ok"])
        g = self.c.get("/api/s1688/config").get_json()
        self.assertEqual((g["auto_order_limit"], g["price_up_warn_pct"], g["auto_scan"]),
                         (3000, 15, False))
        self.assertIn("诚E赊", g["pay_note"])                 # 支付人工确认兜底说明随配置下发
        # auto_scan 关闭时定时任务不动作
        n = q("SELECT COUNT(*) n FROM s1688_purchase_flow", one=True)["n"]
        m._job_flow()
        m._job_supply()
        self.assertEqual(q("SELECT COUNT(*) n FROM s1688_purchase_flow", one=True)["n"], n)
        # 鉴权：未登录 401
        anon = self.app.test_client()
        for path in ("/api/s1688/links", "/api/s1688/board", "/api/s1688/transit",
                     "/api/s1688/stats", "/api/s1688/config"):
            self.assertEqual(anon.get(path).status_code, 401, path)
        # seed 幂等
        n_link = q("SELECT COUNT(*) n FROM s1688_supply_links", one=True)["n"]
        n_flow = q("SELECT COUNT(*) n FROM s1688_purchase_flow", one=True)["n"]
        n_shop = q("SELECT COUNT(*) n FROM shops", one=True)["n"]
        m.seed_demo()
        m.seed_demo()
        self.assertEqual(q("SELECT COUNT(*) n FROM s1688_supply_links", one=True)["n"], n_link)
        self.assertEqual(q("SELECT COUNT(*) n FROM s1688_purchase_flow", one=True)["n"], n_flow)
        self.assertEqual(q("SELECT COUNT(*) n FROM shops", one=True)["n"], n_shop)
        # 模块元信息 / 前端文件就位 / 定时任务注册
        self.assertEqual((m.MODULE["key"], m.MODULE["label"], m.MODULE["icon"], m.MODULE["order"]),
                         ("s1688", "1688货源", "🧧", 22))
        mods = self.c.get("/api/modules").get_json()["rows"]
        me = next(r for r in mods if r["key"] == "s1688")
        self.assertTrue(me["js"])
        self.assertEqual([j[0] for j in m.JOBS], ["1688采购流转", "1688断货预警"])
        # 搜索接口（mock）
        sr = self.c.get("/api/s1688/search?keyword=充电器").get_json()
        self.assertTrue(sr["ok"] and sr["mock"] and len(sr["rows"]) > 0)
        self.assertEqual(self.c.get("/api/s1688/search").status_code, 400)


    def test_16_flow_detail_po_text_summary_refresh(self):
        # 明细时间线：终态单六节点全 done 且时间戳齐全
        done_flow = q("SELECT * FROM s1688_purchase_flow WHERE status='OUTBOUND' "
                      "ORDER BY id DESC", one=True)
        r = self.c.get(f"/api/s1688/flows/{done_flow['id']}").get_json()
        self.assertTrue(r["ok"])
        self.assertEqual([t["state"] for t in r["timeline"]], m.STATES)
        self.assertTrue(all(t["done"] for t in r["timeline"]))
        self.assertTrue(all(t["time"] for t in r["timeline"][1:]))
        # 进行中单：done 截止到当前状态
        pend = q("SELECT * FROM s1688_purchase_flow WHERE status='PENDING' ORDER BY id", one=True)
        r2 = self.c.get(f"/api/s1688/flows/{pend['id']}").get_json()
        self.assertEqual([t["done"] for t in r2["timeline"]],
                         [True, False, False, False, False, False])
        self.assertEqual(self.c.get("/api/s1688/flows/99999").status_code, 404)
        # 文字采购单：含货源链接/数量/中转仓收货人/人工下单提示
        po = self.c.get(f"/api/s1688/flows/{pend['id']}/po_text").get_json()
        self.assertTrue(po["ok"])
        self.assertIn(f"detail.1688.com/offer/{pend['offer_id']}.html", po["text"])
        self.assertIn(f"{pend['qty']} 件", po["text"])
        self.assertIn(m.TRANSIT_WH_ADDRESS["fullName"], po["text"])
        self.assertIn("人工", po["text"])                      # 待下单单据提示人工兜底
        self.assertEqual(self.c.get("/api/s1688/flows/99999/po_text").status_code, 404)
        # 货源报价刷新：checked_at 更新且状态回写（mock_flux 已关，确定性）
        link = q("""SELECT l.* FROM s1688_supply_links l JOIN products p ON p.id=l.product_id
                    WHERE p.sku='SKU-T002' AND l.enabled=1""", one=True)
        rf = self.c.post(f"/api/s1688/links/{link['id']}/refresh").get_json()
        self.assertTrue(rf["ok"])
        self.assertIn(rf["status"], ("NORMAL", "PRICE_UP", "OFFSHELF"))
        self.assertIsNotNone(rf["last_price"])
        self.assertTrue(rf["checked"])
        self.assertEqual(self.c.post("/api/s1688/links/99999/refresh").status_code, 404)
        # 采购汇总：待人工/总量口径与表内一致，曲线 12 个点
        sm = self.c.get("/api/s1688/summary").get_json()
        self.assertEqual(sm["manual_pending"]["n"],
                         q("SELECT COUNT(*) n FROM s1688_purchase_flow WHERE status='PENDING'",
                           one=True)["n"])
        self.assertEqual(sm["total"]["n"],
                         q("SELECT COUNT(*) n FROM s1688_purchase_flow", one=True)["n"])
        self.assertEqual(len(sm["series"]), 12)
        self.assertEqual(sum(sm["series"]),
                         q("SELECT COUNT(*) n FROM s1688_purchase_flow WHERE ordered_at IS NOT NULL "
                           "AND ordered_at>=?", (now() - 12 * 3600,), one=True)["n"])
        self.assertLessEqual(round(sum(r["amount"] for r in sm["by_supplier"]), 2),
                             sm["total"]["amount"] + 0.01)    # TOP10 供应商 ≤ 全量


if __name__ == "__main__":
    unittest.main(verbosity=2)
