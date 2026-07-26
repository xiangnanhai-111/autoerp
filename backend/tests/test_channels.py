"""渠道接入模块测试：五平台签名算法固定向量断言、REGISTRY 注册、连通性自检、
店铺接入向导、抓单监控统计、限流配置、鉴权与适配器实例化。
运行：cd backend && python -m unittest tests.test_channels -v
"""
import os, json, time, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_channels.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_channels.db"):
    os.remove("/tmp/erp_test_channels.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.adapters import REGISTRY, get_adapter  # noqa: E402
from app.adapters.jd import jd_sign  # noqa: E402
from app.adapters.pdd import pdd_sign  # noqa: E402
from app.adapters.douyin import dy_sign, dy_marshal  # noqa: E402
from app.adapters.amazon import (refresh_lwa_token, sigv4_signature,  # noqa: E402
                                 sigv4_string_to_sign, _lwa_cache)
from app.adapters.shopee import shopee_sign  # noqa: E402


class TestChannels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    # ---------- A. 适配器签名算法（固定输入 → 固定输出断言） ----------
    def test_01_registry_complete(self):
        for key in ("mock", "taobao", "jd", "pdd", "douyin", "amazon", "shopee"):
            self.assertIn(key, REGISTRY, f"REGISTRY 缺少 {key}")
            self.assertEqual(REGISTRY[key].platform, key)

    def test_02_jd_sign(self):
        params = {"method": "jingdong.pop.order.search", "app_key": "testkey",
                  "access_token": "tok123", "timestamp": "2026-01-01 12:00:00",
                  "format": "json", "v": "2.0", "sign_method": "md5",
                  "360buy_param_json": '{"page":1}'}
        self.assertEqual(jd_sign(params, "testsecret"), "31829652DF25E342765DF27367E55634")
        # sign 参数自身与 None 值不参与签名
        self.assertEqual(jd_sign({**params, "sign": "XXX", "empty": None}, "testsecret"),
                         "31829652DF25E342765DF27367E55634")
        self.assertTrue(jd_sign(params, "testsecret").isupper())

    def test_03_pdd_sign(self):
        params = {"type": "pdd.order.list.get", "client_id": "cid", "access_token": "tok",
                  "timestamp": "1760000000", "data_type": "JSON", "version": "V1", "page": "1"}
        self.assertEqual(pdd_sign(params, "csecret"), "1B8B08BB0735C468DE12539798A2A92D")
        self.assertTrue(pdd_sign(params, "csecret").isupper())          # 拼多多要求大写
        self.assertNotEqual(pdd_sign(params, "other"), pdd_sign(params, "csecret"))

    def test_04_douyin_sign_and_marshal(self):
        # marshal 规范：key 递归升序、无空格
        self.assertEqual(dy_marshal({"size": 10, "page": 0, "order_status": 2}),
                         '{"order_status":2,"page":0,"size":10}')
        self.assertEqual(dy_marshal(None), "{}")
        pj = dy_marshal({"page": 0, "size": 10, "order_status": 2})
        sig = dy_sign("dyak", "order.searchList", pj, "2026-01-01 12:00:00", "dysecret")
        self.assertEqual(sig, "571d14ab4c57d5764d4f82119ab42b5a3758286947b1bcbead77de3a45481a13")
        self.assertEqual(len(sig), 64)      # HMAC-SHA256 十六进制

    def test_05_amazon_sigv4_and_lwa(self):
        # AWS 官方文档测试向量（iam ListUsers / AKIDEXAMPLE）
        sts, signed = sigv4_string_to_sign(
            "GET", "iam.amazonaws.com", "/", {"Action": "ListUsers", "Version": "2010-05-08"},
            {"content-type": "application/x-www-form-urlencoded; charset=utf-8",
             "x-amz-date": "20150830T123600Z"},
            "", "20150830T123600Z", "us-east-1", "iam")
        self.assertEqual(signed, "content-type;host;x-amz-date")
        self.assertEqual(
            sigv4_signature("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
                            "20150830T123600Z", "us-east-1", "iam", sts),
            "5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")
        # LWA 刷新流程（stub session，不外呼）：成功缓存 / 失败抛错
        class _Resp:
            def __init__(self, d): self._d = d
            def json(self): return self._d
        class _Sess:
            def __init__(self, d): self.d, self.calls = d, 0
            def post(self, url, **kw):
                self.calls += 1
                assert url.startswith("https://api.amazon.com/auth/o2/token")
                assert kw["data"]["grant_type"] == "refresh_token"
                return _Resp(self.d)
        s = _Sess({"access_token": "Atza|abc", "expires_in": 3600})
        self.assertEqual(refresh_lwa_token("cid", "cs", "rt-test-1", session=s), "Atza|abc")
        self.assertEqual(refresh_lwa_token("cid", "cs", "rt-test-1", session=s), "Atza|abc")
        self.assertEqual(s.calls, 1)        # 第二次命中缓存
        _lwa_cache.clear()
        with self.assertRaises(RuntimeError):
            refresh_lwa_token("cid", "cs", "rt-bad", session=_Sess({"error": "invalid_grant"}))

    def test_06_shopee_sign(self):
        # 店铺级 API：partner_id + path + timestamp + access_token + shop_id
        self.assertEqual(
            shopee_sign("100001", "/api/v2/order/get_order_list", 1760000000, "pkey", "atok", "200001"),
            "e1992ae6143fef722928e36415dd6e1a49eb6a8803d7380a1384827f84aa2ee4")
        # 公共 API（无 token/shop_id）与店铺级结果必须不同
        pub = shopee_sign("100001", "/api/v2/order/get_order_list", 1760000000, "pkey")
        self.assertEqual(len(pub), 64)
        self.assertNotEqual(pub, "e1992ae6143fef722928e36415dd6e1a49eb6a8803d7380a1384827f84aa2ee4")

    def test_07_adapters_instantiate_no_crash(self):
        shop = {"id": 999, "code": "T", "name": "t", "adapter": "x", "config_json": "{}"}
        for key, cls in REGISTRY.items():
            adp = cls(dict(shop, adapter=key))
            self.assertEqual(adp.platform, key)
            if key not in ("mock", "csv"):   # 真实骨架业务方法必须精确抛 NotImplementedError（mock/csv 本地通道除外）
                with self.assertRaises(NotImplementedError):
                    adp.fetch_new_orders()
                with self.assertRaises(NotImplementedError):
                    adp.push_inventory({})
                self.assertEqual(adp.fetch_cancellations(), [])
        # get_adapter 未知适配器回退 mock 不崩
        self.assertEqual(get_adapter(dict(shop, adapter="no_such")).platform, "mock")

    # ---------- B. 渠道接入管理模块 ----------
    def test_08_auth_required(self):
        anon = self.app.test_client()
        for p in ("/api/channels/platforms", "/api/channels/overview", "/api/channels/monitor",
                  "/api/channels/ratelimits", "/api/channels/docs"):
            self.assertEqual(anon.get(p).status_code, 401, p)
        self.assertEqual(self.c.get("/api/channels/platforms").status_code, 200)

    def test_09_platforms_catalog(self):
        d = self.c.get("/api/channels/platforms").get_json()
        keys = {r["key"] for r in d["rows"]}
        self.assertTrue({"mock", "taobao", "jd", "pdd", "douyin", "amazon", "shopee"} <= keys)
        jd = next(r for r in d["rows"] if r["key"] == "jd")
        self.assertEqual({f["key"] for f in jd["fields"] if f["required"]},
                         {"app_key", "app_secret", "access_token"})
        self.assertIn("open.jd.com", jd["apply_url"])

    def test_10_create_shop_wizard(self):
        r = self.c.post("/api/channels/shops", json={
            "code": "SHP01", "name": "Shopee 新加坡店", "platform": "shopee",
            "credentials": {"partner_id": "100001", "partner_key": "pk", "shop_id": "200001",
                            "access_token": "tok"}}).get_json()
        self.assertTrue(r["ok"])
        shop = q("SELECT * FROM shops WHERE code='SHP01'", one=True)
        self.assertEqual(shop["adapter"], "shopee")
        from app.vault import dec_config
        cfg = dec_config(shop["config_json"])
        self.assertEqual(cfg["partner_id"], "100001")
        self.assertEqual(r["selftest"]["label"], "已配置(未验证)")     # 凭证齐全
        # 异常分支：重复编码 / 未知平台 / 缺名称
        self.assertEqual(self.c.post("/api/channels/shops", json={
            "code": "SHP01", "name": "x", "platform": "shopee"}).status_code, 400)
        self.assertEqual(self.c.post("/api/channels/shops", json={
            "code": "NEW9", "name": "x", "platform": "ebay"}).status_code, 400)
        self.assertEqual(self.c.post("/api/channels/shops", json={
            "code": "", "name": "x", "platform": "mock"}).status_code, 400)

    def test_11_selftest_pending_and_mock_ok(self):
        # 真实适配器未配密钥 → 待配置
        r = self.c.post("/api/channels/shops", json={
            "code": "JD99", "name": "京东未配店", "platform": "jd", "credentials": {}}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["selftest"]["label"], "待配置")
        st = self.c.get(f"/api/channels/selftest/{r['id']}").get_json()
        self.assertEqual(st["status"], "pending")
        self.assertEqual(st["label"], "待配置")
        for k in ("app_key", "app_secret", "access_token"):
            self.assertIn(k, st["detail"])
        # mock 自检 ok（seed 店铺 TB01 为 mock）
        mock_shop = q("SELECT * FROM shops WHERE adapter='mock' ORDER BY id LIMIT 1", one=True)
        st2 = self.c.get(f"/api/channels/selftest/{mock_shop['id']}").get_json()
        self.assertEqual(st2["status"], "ok")
        self.assertEqual(self.c.get("/api/channels/selftest/99999").status_code, 404)

    def test_12_overview(self):
        d = self.c.get("/api/channels/overview").get_json()
        by = {r["adapter"]: r for r in d["rows"]}
        self.assertEqual(len(by), len(REGISTRY))
        self.assertEqual(by["mock"]["kind"], "模拟")
        self.assertGreaterEqual(by["mock"]["shop_count"], 5)      # seed 5 家 mock 店
        self.assertEqual(by["jd"]["class_name"], "JdAdapter")
        jd_states = [s["selftest"]["status"] for s in by["jd"]["shops"]]
        self.assertIn("pending", jd_states)                       # test_11 创建的未配置店

    def test_13_monitor_order_stats(self):
        shop = q("SELECT * FROM shops WHERE code='TB01'", one=True)
        base = q("SELECT COUNT(*) n FROM orders WHERE shop_id=?", (shop["id"],), one=True)["n"]
        for i in range(3):
            x("INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at,paid_at) "
              "VALUES(?,?,?,?,'NEW',?,?)",
              (shop["id"], f"TCH-{i}", "测试买家", 100 + i, now(), now()))
        d = self.c.get("/api/channels/monitor").get_json()
        row = next(r for r in d["rows"] if r["code"] == "TB01")
        self.assertEqual(row["total_orders"], base + 3)           # 渠道单量统计正确
        self.assertGreaterEqual(row["orders_24h"], 3)
        self.assertNotEqual(row["last_order"], "-")
        self.assertEqual(d["total"]["orders"], sum(r["total_orders"] for r in d["rows"]))
        # 监控采样任务：JD99 未配置店铺应累计失败次数
        from app.modules.channels import _job_monitor
        _job_monitor()
        d2 = self.c.get("/api/channels/monitor").get_json()
        jd99 = next(r for r in d2["rows"] if r["code"] == "JD99")
        self.assertGreaterEqual(jd99["failed"], 1)
        self.assertGreaterEqual(jd99["checks"], 1)

    def test_14_ratelimits(self):
        d = self.c.get("/api/channels/ratelimits").get_json()
        by = {r["platform"]: r for r in d["rows"]}
        self.assertTrue(set(REGISTRY) <= set(by))                 # 每平台都有默认限流
        self.assertLessEqual(by["pdd"]["qps"], by["mock"]["qps"])
        r = self.c.post("/api/channels/ratelimits/jd",
                        json={"qps": 8, "daily_quota": 200000, "burst": 16, "note": "大促临时提额"}).get_json()
        self.assertTrue(r["ok"])
        row = q("SELECT * FROM channels_rate_limits WHERE platform='jd'", one=True)
        self.assertEqual(row["qps"], 8)
        self.assertEqual(row["daily_quota"], 200000)
        self.assertEqual(row["note"], "大促临时提额")
        # 异常分支：未知平台 / 非法数值
        self.assertEqual(self.c.post("/api/channels/ratelimits/ebay", json={"qps": 1}).status_code, 400)
        self.assertEqual(self.c.post("/api/channels/ratelimits/jd", json={"qps": -1}).status_code, 400)
        self.assertEqual(self.c.post("/api/channels/ratelimits/jd", json={"qps": "abc"}).status_code, 400)

    def test_15_docs(self):
        d = self.c.get("/api/channels/docs").get_json()
        by = {r["key"]: r for r in d["rows"]}
        self.assertEqual(len(by), len(REGISTRY))
        for key, r in by.items():
            self.assertGreaterEqual(len(r["checklist"]), 3, key)  # 每平台都有接入 checklist
        self.assertIn("open.shopee.com", by["shopee"]["apply_url"])
        self.assertTrue(any("灰度" in c for c in by["jd"]["checklist"]))
        self.assertIn("HMAC-SHA256", by["douyin"]["sign_algo"])   # 签名算法参考随文档下发
        self.assertIn("MD5", by["jd"]["sign_algo"])
        self.assertEqual(by["pdd"]["rate_limit"]["qps"], 5)       # 文档页联动限流基线

    def test_16_seed_idempotent_and_module_meta(self):
        from app.modules import channels as m
        n1 = q("SELECT COUNT(*) n FROM channels_rate_limits", one=True)["n"]
        m.seed_demo()
        m.seed_demo()
        self.assertEqual(q("SELECT COUNT(*) n FROM channels_rate_limits", one=True)["n"], n1)
        self.assertEqual(m.MODULE["key"], "channels")
        self.assertEqual(m.MODULE["label"], "渠道接入")
        self.assertEqual(m.MODULE["order"], 20)
        mods = self.c.get("/api/modules").get_json()["rows"]
        me = next(x for x in mods if x["key"] == "channels")
        self.assertTrue(me["js"])                                 # 前端文件已就位

    # ---------- C. 适配器辅助能力 + 模块扩展 ----------
    def test_17_jd_helpers(self):
        from app.adapters.jd import jd_response_key, CARRIER_MAP, ERROR_CODES
        self.assertEqual(jd_response_key("jingdong.pop.order.search"),
                         ("jingdong_pop_order_search_responce", "jingdong_pop_order_search_response"))
        self.assertEqual(CARRIER_MAP["ZTO"], 463)
        self.assertIn("19", ERROR_CODES)      # 签名错误排障提示

    def test_18_pdd_split_windows(self):
        from app.adapters.pdd import pdd_split_windows
        w = pdd_split_windows(0, 4000, span=1800, overlap=60)
        self.assertEqual(w, [(0, 1800), (1740, 3600), (3540, 4000)])
        for a, b in w:
            self.assertLessEqual(b - a, 1800 + 60)               # 不超平台 30 分钟上限+重叠
        self.assertEqual(pdd_split_windows(100, 100), [])         # 空窗口
        self.assertEqual(pdd_split_windows(0, 600), [(0, 600)])   # 单窗口不加重叠

    def test_19_douyin_push_verify(self):
        import hashlib as h
        from app.adapters.douyin import dy_verify_push
        body = '[{"tag":"100","msg_id":"1","data":{"p_id":"3456","order_status":2}}]'
        good = h.md5(f"ak{body}secret".encode()).hexdigest()
        self.assertTrue(dy_verify_push("ak", "secret", body, good))
        self.assertFalse(dy_verify_push("ak", "secret", body, good[:-1] + "0"))
        self.assertFalse(dy_verify_push("ak", "wrong", body, good))
        self.assertFalse(dy_verify_push("ak", "secret", body, None))

    def test_20_amazon_header_and_marketplaces(self):
        from app.adapters.amazon import sigv4_authorization_header, MARKETPLACE_IDS
        # AWS 官方文档完整 Authorization 头示例互验
        hdr = sigv4_authorization_header(
            "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
            "GET", "iam.amazonaws.com", "/", {"Action": "ListUsers", "Version": "2010-05-08"},
            {"content-type": "application/x-www-form-urlencoded; charset=utf-8",
             "x-amz-date": "20150830T123600Z"},
            "", "20150830T123600Z", "us-east-1", "iam")
        self.assertEqual(hdr,
            "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, "
            "SignedHeaders=content-type;host;x-amz-date, "
            "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")
        self.assertEqual(MARKETPLACE_IDS["US"], "ATVPDKIKX0DER")
        self.assertEqual(MARKETPLACE_IDS["JP"], "A1VC38T7YXB528")

    def test_21_shopee_auth_url(self):
        from app.adapters.shopee import build_auth_url
        url = build_auth_url("100001", "pkey", "https://erp.example.com/cb", timestamp=1760000000)
        expect_sign = shopee_sign("100001", "/api/v2/shop/auth_partner", 1760000000, "pkey")
        self.assertIn("partner_id=100001", url)
        self.assertIn("timestamp=1760000000", url)
        self.assertIn(f"sign={expect_sign}", url)
        self.assertIn("redirect=https%3A%2F%2Ferp.example.com%2Fcb", url)   # redirect 必须 URL 编码
        self.assertTrue(url.startswith("https://partner.shopeemobile.com/api/v2/shop/auth_partner?"))
        self.assertIn("test-stable", build_auth_url("1", "k", "https://x", test_env=True))

    def test_22_update_credentials(self):
        shop = q("SELECT * FROM shops WHERE code='JD99'", one=True)   # test_11 创建的待配置店
        r = self.c.post(f"/api/channels/shops/{shop['id']}/credentials", json={
            "credentials": {"app_key": "jk", "app_secret": "js", "access_token": "jt"}}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(sorted(r["changed"]), ["access_token", "app_key", "app_secret"])
        self.assertEqual(r["selftest"]["label"], "已配置(未验证)")     # 待配置 → 已配置
        from app.vault import dec_config
        cfg = dec_config(q("SELECT config_json FROM shops WHERE id=?", (shop["id"],), one=True)["config_json"])
        self.assertEqual(cfg["app_key"], "jk")
        # 异常分支：非法字段 / 空 body / 店铺不存在
        self.assertEqual(self.c.post(f"/api/channels/shops/{shop['id']}/credentials",
                                     json={"credentials": {"hacker_field": "x"}}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/channels/shops/{shop['id']}/credentials",
                                     json={"credentials": {}}).status_code, 400)
        self.assertEqual(self.c.post("/api/channels/shops/99999/credentials",
                                     json={"credentials": {"app_key": "x"}}).status_code, 404)

    def test_23_monitor_detail(self):
        shop = q("SELECT * FROM shops WHERE code='TB01'", one=True)
        d = self.c.get(f"/api/channels/monitor/{shop['id']}").get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["shop"]["code"], "TB01")
        self.assertGreaterEqual(len(d["samples"]), 1)             # seed + test_13 至少采样过
        self.assertEqual(len(d["series"]), len(d["samples"]))
        self.assertEqual(self.c.get("/api/channels/monitor/99999").status_code, 404)

    def test_24_ratelimit_token_bucket(self):
        from app.modules.channels import _TokenBucket
        tb = _TokenBucket()
        t0 = 1000.0
        self.assertEqual(sum(1 for _ in range(20) if tb.allow("p", qps=5, burst=8, at=t0)), 8)
        # 1 秒后按 QPS=5 回填 5 个令牌
        self.assertEqual(sum(1 for _ in range(20) if tb.allow("p", qps=5, burst=8, at=t0 + 1)), 5)
        # probe 接口：瞬时连发放行数 = burst
        self.c.post("/api/channels/ratelimits/pdd", json={"qps": 5, "daily_quota": 100000, "burst": 8})
        r = self.c.post("/api/channels/ratelimits/pdd/probe", json={"calls": 30}).get_json()
        self.assertEqual((r["allowed"], r["denied"]), (8, 22))
        self.assertEqual(self.c.post("/api/channels/ratelimits/ebay/probe", json={"calls": 5}).status_code, 400)

    def test_25_signtool_endpoint(self):
        # 签名联调工具的结果必须与直接调用适配器签名函数一致
        params = {"method": "jingdong.pop.order.search", "app_key": "testkey",
                  "access_token": "tok123", "timestamp": "2026-01-01 12:00:00",
                  "format": "json", "v": "2.0", "sign_method": "md5",
                  "360buy_param_json": '{"page":1}'}
        r = self.c.post("/api/channels/signtool",
                        json={"platform": "jd", "secret": "testsecret", "params": params}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["sign"], "31829652DF25E342765DF27367E55634")
        r2 = self.c.post("/api/channels/signtool", json={
            "platform": "douyin", "secret": "dysecret",
            "params": {"app_key": "dyak", "method": "order.searchList",
                       "timestamp": "2026-01-01 12:00:00",
                       "biz": {"page": 0, "size": 10, "order_status": 2}}}).get_json()
        self.assertEqual(r2["sign"], "571d14ab4c57d5764d4f82119ab42b5a3758286947b1bcbead77de3a45481a13")
        r3 = self.c.post("/api/channels/signtool", json={
            "platform": "shopee", "secret": "pkey",
            "params": {"partner_id": "100001", "path": "/api/v2/order/get_order_list",
                       "timestamp": "1760000000", "access_token": "atok", "shop_id": "200001"}}).get_json()
        self.assertEqual(r3["sign"], "e1992ae6143fef722928e36415dd6e1a49eb6a8803d7380a1384827f84aa2ee4")
        # mock 无签名 / 非法参数
        self.assertEqual(self.c.post("/api/channels/signtool",
                                     json={"platform": "mock", "params": {}}).status_code, 400)
        self.assertEqual(self.c.post("/api/channels/signtool",
                                     json={"platform": "jd", "params": "notdict"}).status_code, 400)

    def test_26_douyin_push_endpoint(self):
        import hashlib as h
        sid = x("INSERT INTO shops(code,name,platform,adapter,enabled,config_json) "
                "VALUES('DYP1','抖店推送测试店','抖音小店','douyin',1,?)",
                (json.dumps({"app_key": "pak", "app_secret": "psec", "access_token": "t"}),))
        body = '[{"tag":"100","msg_id":"m1","data":{"p_id":"12345","order_status":2}}]'
        good = h.md5(f"pak{body}psec".encode()).hexdigest()
        # 验签通过 → code=0 并落推送日志
        r = self.c.post(f"/api/channels/push/douyin/{sid}", data=body,
                        headers={"event-sign": good, "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["code"], 0)
        row = q("SELECT * FROM channels_push_log WHERE shop_id=? ORDER BY id DESC", (sid,))[0]
        self.assertEqual((row["verified"], row["topic"], row["platform"]), (1, "100", "douyin"))
        # 验签失败 → 400 且日志记 verified=0
        r2 = self.c.post(f"/api/channels/push/douyin/{sid}", data=body,
                         headers={"event-sign": "bad", "Content-Type": "application/json"})
        self.assertEqual(r2.status_code, 400)
        self.assertEqual(q("SELECT verified FROM channels_push_log WHERE shop_id=? "
                           "ORDER BY id DESC", (sid,))[0]["verified"], 0)
        self.assertEqual(self.c.post("/api/channels/push/douyin/99999", data=body).status_code, 404)
        lg = self.c.get("/api/channels/push/log").get_json()
        self.assertGreaterEqual(len(lg["rows"]), 2)
        self.assertEqual(lg["rows"][0]["shop_name"], "抖店推送测试店")

    def test_27_decrypt_frameworks_and_constants(self):
        # 各平台敏感信息解密框架就位（未实现前必须精确抛 NotImplementedError）
        shop = {"id": 1, "code": "T", "name": "t", "config_json": "{}"}
        from app.adapters.jd import JdAdapter
        from app.adapters.pdd import PddAdapter
        from app.adapters.douyin import DouyinAdapter
        from app.adapters.amazon import AmazonAdapter, FEED_TYPES, REPORT_TYPES
        from app.adapters.shopee import SITE_HOSTS
        with self.assertRaises(NotImplementedError):
            JdAdapter(dict(shop, adapter="jd")).decrypt_sensitive(["cipher"])
        with self.assertRaises(NotImplementedError):
            PddAdapter(dict(shop, adapter="pdd")).decrypt_order_fields([])
        with self.assertRaises(NotImplementedError):
            DouyinAdapter(dict(shop, adapter="douyin")).decrypt_address([])
        with self.assertRaises(NotImplementedError):
            JdAdapter(dict(shop, adapter="jd")).refresh_token()
        with self.assertRaises(NotImplementedError):
            AmazonAdapter(dict(shop, adapter="amazon")).fetch_report("settlement", "", "")
        self.assertEqual(FEED_TYPES["fulfillment"], "POST_ORDER_FULFILLMENT_DATA")
        self.assertEqual(REPORT_TYPES["settlement"], "GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2")
        self.assertIn("BR", SITE_HOSTS)


if __name__ == "__main__":
    unittest.main()
