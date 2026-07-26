"""阶段 0 验收测试：全局权限强拦截（P0）+ 首启强制改密（P1-1）。

不设置 ERP_ADMIN_PASS：验证默认密码首登强制改密的完整流程；
之后用改过的 admin 密码 + 演示账号验证「角色 × 资源 × 读写」全局矩阵，
重点断言 QA 实测过的四个越权端点对只读账号全部 403。

运行：cd backend && python -m unittest tests.test_authz -v
"""
import os
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_authz.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.pop("ERP_ADMIN_PASS", None)  # 必须走「默认密码→强制改密」路径
if os.path.exists("/tmp/erp_test_authz.db"):
    os.remove("/tmp/erp_test_authz.db")

from app import create_app  # noqa: E402
from app.db import q  # noqa: E402

ADMIN_NEW_PW = "S3cure-Admin-2026"

# QA_REPORT 实测的四个 P0 越权端点（只读账号当时全部 200 放行）
P0_ENDPOINTS = [
    ("/api/inventory/adjust", {"product_id": 1, "warehouse_id": 1, "delta": 1000}),
    ("/api/control/pause", {}),
    ("/api/rules/1", {"params_json": "{}", "enabled": 1}),
    ("/api/shops/1/toggle", {}),
]


class TestAuthz(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.admin = cls.app.test_client()
        # 首登：默认密码可登录，但 must_change=True
        r = cls.admin.post("/api/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200 and r.get_json()["must_change"] is True
        # 改密前一切业务接口 403
        assert cls.admin.get("/api/dashboard").status_code == 403
        # 改密后恢复
        r = cls.admin.post("/api/rbac/change_password",
                           json={"old": "admin123", "new": ADMIN_NEW_PW})
        assert r.status_code == 200, r.get_json()
        assert cls.admin.get("/api/dashboard").status_code == 200

    def login(self, username, password):
        c = self.app.test_client()
        r = c.post("/api/login", json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200, f"{username} 登录失败: {r.get_json()}")
        return c

    # ---------- 强制改密 ----------
    def test_01_old_password_rejected_after_change(self):
        c = self.app.test_client()
        r = c.post("/api/login", json={"username": "admin", "password": "admin123"})
        self.assertEqual(r.status_code, 401, "旧默认密码必须失效")

    def test_02_must_change_flag_cleared(self):
        u = q("SELECT must_change_pw FROM rbac_users WHERE username='admin'", one=True)
        self.assertEqual(u["must_change_pw"], 0)

    def test_03_reset_password_forces_change_on_next_login(self):
        uid = q("SELECT id FROM rbac_users WHERE username='view1'", one=True)["id"]
        r = self.admin.post(f"/api/rbac/users/{uid}/reset_password",
                            json={"password": "temp-pw-123"})
        self.assertEqual(r.status_code, 200)
        c = self.app.test_client()
        r = c.post("/api/login", json={"username": "view1", "password": "temp-pw-123"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["must_change"])
        self.assertEqual(c.get("/api/orders").status_code, 403)
        r = c.post("/api/rbac/change_password",
                   json={"old": "temp-pw-123", "new": "view123456x"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(c.get("/api/orders").status_code, 200)

    # ---------- P0 四端点：只读账号必须全部 403 ----------
    def test_10_viewer_blocked_on_p0_endpoints(self):
        c = self.login("view1", "view123456x")
        for path, body in P0_ENDPOINTS:
            r = c.post(path, json=body)
            self.assertEqual(r.status_code, 403, f"view1 POST {path} 应 403，实际 {r.status_code}")

    def test_11_viewer_can_read_everywhere(self):
        c = self.login("view1", "view123456x")
        for path in ["/api/dashboard", "/api/orders", "/api/inventory", "/api/purchases",
                     "/api/finance", "/api/settings", "/api/wms/dashboard", "/api/reports/kpi"]:
            r = c.get(path)
            self.assertIn(r.status_code, (200, 404),
                          f"view1 GET {path} 应放行（read=1），实际 {r.status_code}")

    # ---------- 角色矩阵 ----------
    def test_20_ops_matrix(self):
        c = self.login("ops1", "ops123456")
        self.assertEqual(c.post("/api/inventory/adjust", json={
            "product_id": 1, "warehouse_id": 1, "delta": 1}).status_code, 200)  # ops 库存可写
        self.assertEqual(c.get("/api/finance").status_code, 403)   # 财务不可读
        self.assertEqual(c.post("/api/control/pause", json={}).status_code, 403)  # 设置不可写
        self.assertEqual(c.get("/api/orders").status_code, 200)

    def test_21_finance_matrix(self):
        c = self.login("fin1", "fin123456")
        self.assertEqual(c.get("/api/finance").status_code, 200)
        self.assertEqual(c.get("/api/orders").status_code, 403)
        self.assertEqual(c.post("/api/inventory/adjust", json={
            "product_id": 1, "warehouse_id": 1, "delta": 1}).status_code, 403)

    def test_22_module_write_denied_by_default(self):
        """插件模块默认写权限仅 admin：非 admin 写任何模块端点应 403。"""
        c = self.login("ops1", "ops123456")
        for path in ["/api/crm/blacklist", "/api/wms/locations", "/api/notify/channels"]:
            r = c.post(path, json={})
            self.assertEqual(r.status_code, 403, f"ops1 POST {path} 应 403，实际 {r.status_code}")

    def test_23_unknown_resource_denied(self):
        """未登记资源 deny-by-default：新端点忘了配权限时非 admin 一律拦下。"""
        c = self.login("view1", "view123456x")
        self.assertEqual(c.post("/api/nonexistent/thing", json={}).status_code, 403)

    def test_24_admin_full_access(self):
        self.assertEqual(self.admin.post("/api/control/pause", json={}).status_code, 200)
        self.assertEqual(self.admin.post("/api/control/resume", json={}).status_code, 200)

    # ---------- 核心登录无后门 ----------
    def test_30_no_hardcoded_admin(self):
        import inspect
        from app import api
        src = inspect.getsource(api)
        self.assertNotIn("admin123", src, "核心 api.py 不得再包含硬编码密码")


if __name__ == "__main__":
    unittest.main()
