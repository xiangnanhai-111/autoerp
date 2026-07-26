"""用户与审计（RBAC）模块测试。

覆盖：多用户登录（rbac 通道 + 核心登录框拦截通道 + admin 兼容）、pbkdf2 密码哈希
不可逆与验证、连续 5 次失败锁定 10 分钟（含到期解锁与手动解锁）、权限矩阵默认值/
保存/查询（/can）、模块自身接口的强制权限拦截、after_request 审计钩子（记写不记读、
密码脱敏、敏感标红）、用户增删改/启停/重置密码、登录历史、统计卡片与 CSV 导出。

运行：cd backend && python -m unittest tests.test_rbac -v
"""
import os
import time
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_rbac.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_rbac.db"):
    os.remove("/tmp/erp_test_rbac.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import rbac as rbacmod  # noqa: E402


class TestRBAC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()  # admin 会话（rbac 通道登录）
        r = cls.c.post("/api/rbac/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200, "admin 必须能通过 /api/rbac/login 登录"

    # ---------- 工具 ----------
    def login_as(self, username, password, path="/api/rbac/login"):
        c = self.app.test_client()
        r = c.post(path, json={"username": username, "password": password})
        return c, r

    def audit_count(self, **kw):
        where, args = ["1=1"], []
        for k, v in kw.items():
            where.append(f"{k}=?")
            args.append(v)
        return q(f"SELECT COUNT(*) n FROM rbac_audits WHERE {' AND '.join(where)}",
                 args, one=True)["n"]

    # ---------- 1. 登录与会话 ----------
    def test_01_admin_login_and_compat(self):
        """admin 走 rbac 通道与核心 /api/login 通道都可登录；me 返回角色信息。"""
        r = self.c.get("/api/rbac/me")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["user"], "admin")
        self.assertEqual(d["role"], "admin")
        self.assertTrue(d["perms"]["rbac"]["write"])
        # 核心 admin/admin123 兼容通道保持可用
        c2, r2 = self.login_as("admin", "admin123", path="/api/login")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(c2.get("/api/dashboard").status_code, 200)
        # 核心通道登录历史被审计钩子补记
        row = q("SELECT * FROM rbac_login_logs WHERE username='admin' AND success=1 "
                "ORDER BY id DESC LIMIT 1", one=True)
        self.assertIsNotNone(row)

    def test_02_create_user_and_new_user_login(self):
        """建用户 + 新用户通过 /api/rbac/login 登录成功，登录历史有成功记录。"""
        r = self.c.post("/api/rbac/users", json={
            "username": "newops", "password": "Np123456", "name": "新运营", "role": "ops"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        c, lr = self.login_as("newops", "Np123456")
        self.assertEqual(lr.status_code, 200)
        d = lr.get_json()
        self.assertEqual(d["role"], "ops")
        me = c.get("/api/rbac/me").get_json()
        self.assertEqual(me["user"], "newops")
        self.assertEqual(me["role"], "ops")
        n = q("SELECT COUNT(*) n FROM rbac_login_logs WHERE username='newops' AND success=1",
              one=True)["n"]
        self.assertEqual(n, 1)
        # 全局守卫仍然生效：新用户已登录，可访问 /api/dashboard
        self.assertEqual(c.get("/api/dashboard").status_code, 200)

    def test_03_core_login_gate_multiuser(self):
        """核心登录框（/api/login）对非 admin 用户名转交用户表验证，且历史不重复记录。"""
        self.c.post("/api/rbac/users", json={
            "username": "gateuser", "password": "Gate12345", "name": "网关用户", "role": "viewer"})
        before = q("SELECT COUNT(*) n FROM rbac_login_logs WHERE username='gateuser'", one=True)["n"]
        c, r = self.login_as("gateuser", "Gate12345", path="/api/login")
        self.assertEqual(r.status_code, 200)
        me = c.get("/api/rbac/me").get_json()
        self.assertEqual(me["role"], "viewer")
        after = q("SELECT COUNT(*) n FROM rbac_login_logs WHERE username='gateuser'", one=True)["n"]
        self.assertEqual(after - before, 1)  # 视图记录一次，钩子不得重复补记

    def test_04_password_hash_irreversible(self):
        """pbkdf2_hmac：库中无明文、可验证、同密码不同盐得不同哈希。"""
        self.c.post("/api/rbac/users", json={
            "username": "hash_a", "password": "SamePw123", "role": "viewer"})
        self.c.post("/api/rbac/users", json={
            "username": "hash_b", "password": "SamePw123", "role": "viewer"})
        ua = q("SELECT * FROM rbac_users WHERE username='hash_a'", one=True)
        ub = q("SELECT * FROM rbac_users WHERE username='hash_b'", one=True)
        self.assertNotEqual(ua["pass_hash"], "SamePw123")
        self.assertNotIn("SamePw123", ua["pass_hash"])
        self.assertEqual(len(ua["pass_hash"]), 64)  # sha256 hex
        self.assertTrue(rbacmod._verify_pw("SamePw123", ua["salt"], ua["pass_hash"]))
        self.assertFalse(rbacmod._verify_pw("WrongPw123", ua["salt"], ua["pass_hash"]))
        # 随机盐：同密码不同用户哈希必然不同
        self.assertNotEqual(ua["salt"], ub["salt"])
        self.assertNotEqual(ua["pass_hash"], ub["pass_hash"])

    def test_05_lockout_after_5_fails(self):
        """连续 5 次失败锁定 10 分钟：锁定期内正确密码也拒绝；到期自动解锁。"""
        self.c.post("/api/rbac/users", json={
            "username": "locky", "password": "Right1234", "role": "viewer"})
        for i in range(5):
            _, r = self.login_as("locky", f"bad-{i}")
            self.assertEqual(r.status_code, 401, f"第 {i + 1} 次失败应返回 401")
        row = q("SELECT * FROM rbac_lockouts WHERE username='locky'", one=True)
        self.assertEqual(row["fail_count"], 5)
        self.assertGreater(row["locked_until"], now())
        self.assertLessEqual(row["locked_until"], now() + rbacmod.LOCK_SECONDS + 5)
        # 锁定期内：即使密码正确也 423
        _, r = self.login_as("locky", "Right1234")
        self.assertEqual(r.status_code, 423)
        self.assertIn("锁定", r.get_json()["msg"])
        # 模拟锁定到期：内存态 until 拨回过去，应自动清零并放行
        rbacmod._FAILS["locky"]["until"] = time.time() - 1
        _, r = self.login_as("locky", "Right1234")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(q("SELECT 1 FROM rbac_lockouts WHERE username='locky'", one=True))

    def test_06_manual_unlock(self):
        """管理员手动解锁被锁账号。"""
        self.c.post("/api/rbac/users", json={
            "username": "locky2", "password": "Right1234", "role": "viewer"})
        for i in range(5):
            self.login_as("locky2", f"bad-{i}")
        _, r = self.login_as("locky2", "Right1234")
        self.assertEqual(r.status_code, 423)
        r = self.c.post("/api/rbac/unlock", json={"username": "locky2"})
        self.assertTrue(r.get_json()["ok"])
        _, r = self.login_as("locky2", "Right1234")
        self.assertEqual(r.status_code, 200)

    # ---------- 2. 权限矩阵 ----------
    def test_07_default_role_perms(self):
        """内置角色默认权限矩阵正确。"""
        can = rbacmod._can
        self.assertTrue(can("admin", "settings", "write"))       # admin 全权
        self.assertTrue(can("ops", "orders", "write"))
        self.assertTrue(can("ops", "inventory", "write"))
        self.assertTrue(can("ops", "purchases", "write"))
        self.assertTrue(can("ops", "ai", "read"))
        self.assertFalse(can("ops", "finance", "read"))          # 运营不可见财务
        self.assertFalse(can("ops", "rbac", "read"))
        self.assertTrue(can("finance", "finance", "write"))
        self.assertFalse(can("finance", "orders", "write"))
        self.assertTrue(can("viewer", "finance", "read"))        # 只读角色可读一切
        self.assertFalse(can("viewer", "orders", "write"))       # 但不可写
        # 核心 8 资源的矩阵行数：4 角色 × 8 资源 × 2 动作（动态发现的模块另计）
        core = [k for k, _ in rbacmod.RESOURCES]
        marks = ",".join("?" * len(core))
        self.assertEqual(q(f"SELECT COUNT(*) n FROM rbac_perms WHERE resource IN ({marks})",
                           core, one=True)["n"], 64)

    def test_08_perm_matrix_save_and_can_api(self):
        """权限矩阵保存立即生效，/can 查询接口反映变化，reset 可恢复默认。"""
        c, _ = self.login_as("view1", "view123456")
        r = c.get("/api/rbac/can?res=orders&act=write").get_json()
        self.assertFalse(r["allowed"])
        self.assertTrue(c.get("/api/rbac/can?res=orders&act=read").get_json()["allowed"])
        # admin 给 viewer 开 orders 写权限
        r = self.c.post("/api/rbac/perms", json={"perms": [
            {"role": "viewer", "resource": "orders", "action": "write", "allowed": 1}]})
        self.assertEqual(r.get_json()["saved"], 1)
        self.assertTrue(c.get("/api/rbac/can?res=orders&act=write").get_json()["allowed"])
        # admin 行提交会被忽略（管理员权限不可被削减）
        r = self.c.post("/api/rbac/perms", json={"perms": [
            {"role": "admin", "resource": "orders", "action": "write", "allowed": 0}]})
        self.assertEqual(r.get_json()["saved"], 0)
        self.assertTrue(rbacmod._can("admin", "orders", "write"))
        # 恢复 viewer 默认
        self.c.post("/api/rbac/perms/reset", json={"role": "viewer"})
        self.assertFalse(c.get("/api/rbac/can?res=orders&act=write").get_json()["allowed"])

    def test_09_module_self_enforcement(self):
        """本模块接口的后端强制拦截：未登录 401 / 无读权限 403 / 只读角色写 403。"""
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/rbac/users").status_code, 401)   # 全局守卫
        self.assertEqual(anon.post("/api/rbac/users", json={}).status_code, 401)
        ops_c, r = self.login_as("ops1", "ops123456")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(ops_c.get("/api/rbac/audits").status_code, 403)  # ops 无 rbac 读权限
        self.assertEqual(ops_c.post("/api/rbac/users", json={
            "username": "evil", "password": "Evil12345"}).status_code, 403)
        view_c, _ = self.login_as("view1", "view123456")
        self.assertEqual(view_c.get("/api/rbac/audits").status_code, 200)  # viewer 可读
        self.assertEqual(view_c.post("/api/rbac/perms", json={"perms": []}).status_code, 403)
        # 豁免接口对任意已登录角色开放
        self.assertEqual(ops_c.get("/api/rbac/me").status_code, 200)
        self.assertEqual(ops_c.get("/api/rbac/can?res=orders&act=write").status_code, 200)

    # ---------- 3. 操作审计钩子 ----------
    def test_10_audit_hook_records_writes(self):
        """after_request 钩子记录写操作：用户/方法/路径/状态码/IP 齐全，密码脱敏。"""
        before = self.audit_count(path="/api/rbac/users", method="POST")
        self.c.post("/api/rbac/users", json={
            "username": "audited1", "password": "TopSecret99", "name": "被审计", "role": "viewer"})
        after = self.audit_count(path="/api/rbac/users", method="POST")
        self.assertEqual(after - before, 1)
        a = q("SELECT * FROM rbac_audits WHERE path='/api/rbac/users' AND method='POST' "
              "ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(a["user"], "admin")
        self.assertEqual(a["role"], "admin")
        self.assertEqual(a["status"], 200)
        self.assertTrue(a["ip"])
        self.assertGreater(a["ts"], now() - 60)
        # 密码绝不落审计：detail 中密码字段被 *** 脱敏
        self.assertNotIn("TopSecret99", a["detail"])
        self.assertIn("***", a["detail"])
        self.assertIn("audited1", a["detail"])
        # 登录接口只记用户名不记密码
        self.login_as("audited1", "TopSecret99")
        la = q("SELECT * FROM rbac_audits WHERE path='/api/rbac/login' "
               "ORDER BY id DESC LIMIT 1", one=True)
        self.assertIn("audited1", la["detail"])
        self.assertNotIn("TopSecret99", la["detail"])

    def test_11_audit_hook_ignores_reads(self):
        """GET 请求不产生审计记录。"""
        n0 = q("SELECT COUNT(*) n FROM rbac_audits", one=True)["n"]
        self.c.get("/api/rbac/users")
        self.c.get("/api/dashboard")
        self.c.get("/api/orders")
        self.c.get("/api/rbac/stats")
        n1 = q("SELECT COUNT(*) n FROM rbac_audits", one=True)["n"]
        self.assertEqual(n0, n1)

    def test_12_audit_covers_core_api_and_sensitive_flag(self):
        """钩子覆盖核心 /api/* 写操作；DELETE/规则修改/权限修改标记为敏感。"""
        # 核心接口写操作也会被记录（规则修改，且属敏感操作）
        rule = q("SELECT * FROM rules LIMIT 1", one=True)
        if rule:
            self.c.post(f"/api/rules/{rule['id']}",
                        json={"params_json": rule["params_json"], "enabled": 1})
            a = q("SELECT * FROM rbac_audits WHERE path LIKE '/api/rules/%' "
                  "ORDER BY id DESC LIMIT 1", one=True)
            self.assertIsNotNone(a)
            self.assertEqual(a["sensitive"], 1)
        # DELETE 用户 → 敏感
        self.c.post("/api/rbac/users", json={
            "username": "todelete", "password": "Del123456", "role": "viewer"})
        uid = q("SELECT id FROM rbac_users WHERE username='todelete'", one=True)["id"]
        self.c.delete(f"/api/rbac/users/{uid}")
        a = q("SELECT * FROM rbac_audits WHERE method='DELETE' ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(a["path"], f"/api/rbac/users/{uid}")
        self.assertEqual(a["sensitive"], 1)
        self.assertIsNone(q("SELECT 1 FROM rbac_users WHERE username='todelete'", one=True))
        # 权限矩阵修改 → 敏感；普通 toggle → 非敏感
        self.c.post("/api/rbac/perms", json={"perms": []})
        a = q("SELECT sensitive FROM rbac_audits WHERE path='/api/rbac/perms' "
              "ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(a["sensitive"], 1)

    # ---------- 4. 用户生命周期 ----------
    def test_13_user_disable_reset_update(self):
        """启停影响登录；重置密码后旧密码失效；资料/角色可更新；admin 受保护。"""
        self.c.post("/api/rbac/users", json={
            "username": "lifec", "password": "Life12345", "name": "生命周期", "role": "ops"})
        uid = q("SELECT id FROM rbac_users WHERE username='lifec'", one=True)["id"]
        # 停用 → 登录 403
        self.c.post(f"/api/rbac/users/{uid}/toggle")
        _, r = self.login_as("lifec", "Life12345")
        self.assertEqual(r.status_code, 403)
        self.assertIn("停用", r.get_json()["msg"])
        row = q("SELECT * FROM rbac_login_logs WHERE username='lifec' ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(row["success"], 0)
        # 启用 → 恢复
        self.c.post(f"/api/rbac/users/{uid}/toggle")
        _, r = self.login_as("lifec", "Life12345")
        self.assertEqual(r.status_code, 200)
        # 重置密码：旧密码失效、新密码可用
        self.c.post(f"/api/rbac/users/{uid}/reset_password", json={"password": "NewPw6789"})
        _, r = self.login_as("lifec", "Life12345")
        self.assertEqual(r.status_code, 401)
        _, r = self.login_as("lifec", "NewPw6789")
        self.assertEqual(r.status_code, 200)
        # 更新姓名与角色
        self.c.post(f"/api/rbac/users/{uid}", json={"name": "改名了", "role": "finance"})
        u = q("SELECT * FROM rbac_users WHERE id=?", (uid,), one=True)
        self.assertEqual((u["name"], u["role"]), ("改名了", "finance"))
        # 内置 admin 保护：不可删/停/降级
        aid = q("SELECT id FROM rbac_users WHERE username='admin'", one=True)["id"]
        self.assertEqual(self.c.delete(f"/api/rbac/users/{aid}").status_code, 400)
        self.assertEqual(self.c.post(f"/api/rbac/users/{aid}/toggle").status_code, 400)
        self.assertEqual(self.c.post(f"/api/rbac/users/{aid}",
                                     json={"role": "viewer"}).status_code, 400)

    def test_14_change_own_password(self):
        """当前用户修改自己密码：旧密码校验、新密码生效。"""
        self.c.post("/api/rbac/users", json={
            "username": "selfpw", "password": "Old123456", "role": "viewer"})
        c, _ = self.login_as("selfpw", "Old123456")
        r = c.post("/api/rbac/change_password", json={"old": "Wrong", "new": "New123456"})
        self.assertEqual(r.status_code, 400)
        r = c.post("/api/rbac/change_password", json={"old": "Old123456", "new": "New123456"})
        self.assertEqual(r.status_code, 200)
        _, r = self.login_as("selfpw", "Old123456")
        self.assertEqual(r.status_code, 401)
        _, r = self.login_as("selfpw", "New123456")
        self.assertEqual(r.status_code, 200)

    def test_15_user_create_validation(self):
        """建用户参数校验：非法用户名/短密码/重名/非法角色。"""
        bad = [
            {"username": "x", "password": "Abc12345"},                    # 用户名太短
            {"username": "ok_user", "password": "123"},                   # 密码太短
            {"username": "admin", "password": "Abc12345"},                # 重名
            {"username": "ok_user2", "password": "Abc12345", "role": "superman"},  # 非法角色
        ]
        for body in bad:
            r = self.c.post("/api/rbac/users", json=body)
            self.assertEqual(r.status_code, 400, body)

    # ---------- 5. 查询类接口 ----------
    def test_16_audit_list_filters_and_export(self):
        """审计列表筛选（用户/路径/敏感）与 CSV 导出。"""
        d = self.c.get("/api/rbac/audits?user=admin&path=/rbac/users&page=1").get_json()
        self.assertGreater(d["total"], 0)
        for row in d["rows"]:
            self.assertIn("admin", row["user"])
            self.assertIn("/rbac/users", row["path"])
        d = self.c.get("/api/rbac/audits?sensitive=1").get_json()
        self.assertTrue(all(r["sensitive"] == 1 for r in d["rows"]))
        self.assertGreater(d["total"], 0)
        r = self.c.get("/api/rbac/audits/export?sensitive=1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.content_type)
        self.assertIn("路径", r.get_data(as_text=True))

    def test_17_login_logs_and_stats(self):
        """登录历史筛选与统计卡片数据自洽。"""
        d = self.c.get("/api/rbac/login_logs?result=0").get_json()
        self.assertGreater(d["total"], 0)  # 前面测试制造了大量失败
        self.assertTrue(all(r["success"] == 0 for r in d["rows"]))
        st = self.c.get("/api/rbac/stats").get_json()
        self.assertGreaterEqual(st["users_total"], 4)  # 内置 4 演示账号 + 测试新建
        self.assertGreaterEqual(st["users_enabled"], 4)
        self.assertGreater(st["ops_today"], 0)
        self.assertGreater(st["sens_today"], 0)
        self.assertGreater(st["fail_today"], 0)
        self.assertEqual(len(st["series_ops"]), 24)
        self.assertEqual(len(st["series_fail"]), 24)
        self.assertGreater(sum(st["series_ops"]), 0)
        self.assertTrue(any(t["k"] for t in st["top_fail_user"]))

    def test_18_seed_idempotent_and_module_registered(self):
        """seed 幂等（重复执行不重复插入）；模块正确注册进 /api/modules。"""
        n_users = q("SELECT COUNT(*) n FROM rbac_users", one=True)["n"]
        n_perms = q("SELECT COUNT(*) n FROM rbac_perms", one=True)["n"]
        rbacmod.seed_demo()
        rbacmod.seed_demo()
        self.assertEqual(q("SELECT COUNT(*) n FROM rbac_users", one=True)["n"], n_users)
        self.assertEqual(q("SELECT COUNT(*) n FROM rbac_perms", one=True)["n"], n_perms)
        mods = self.c.get("/api/modules").get_json()["rows"]
        m = next((m for m in mods if m["key"] == "rbac"), None)
        self.assertIsNotNone(m)
        self.assertEqual(m["label"], "用户与审计")
        self.assertEqual(m["order"], 15)
        self.assertTrue(m["js"])  # 前端文件已就位


    # ---------- 6. 安全策略 / 权限复制 / 在线状态 ----------
    def test_19_security_policy(self):
        """安全策略持久化并立即生效：改密码最短长度后短密码被拒，恢复后放行。"""
        d = self.c.get("/api/rbac/policy").get_json()
        self.assertEqual(d["policy"]["min_len"], 6)
        self.assertEqual(d["policy"]["lock_max_fails"], 5)
        self.assertEqual(d["policy"]["lock_seconds"], 600)
        # 提高门槛：至少 10 位且必须含数字
        r = self.c.post("/api/rbac/policy", json={"policy": {"min_len": 10, "require_digit": 1}})
        self.assertTrue(r.get_json()["ok"])
        r = self.c.post("/api/rbac/users", json={
            "username": "polshort", "password": "Abcdefg1", "role": "viewer"})  # 8 位，不达标
        self.assertEqual(r.status_code, 400)
        self.assertIn("10", r.get_json()["msg"])
        r = self.c.post("/api/rbac/users", json={
            "username": "polnodigit", "password": "Abcdefghijk", "role": "viewer"})  # 无数字
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/rbac/users", json={
            "username": "polok", "password": "Abcdefghi1", "role": "viewer"})
        self.assertEqual(r.status_code, 200)
        # 恢复默认策略，避免影响其他用例
        self.c.post("/api/rbac/policy", json={"policy": {"min_len": 6, "require_digit": 0}})
        self.assertEqual(rbacmod._policy()["min_len"], 6)
        # 非法参数被拒
        r = self.c.post("/api/rbac/policy", json={"policy": {"min_len": "abc"}})
        self.assertEqual(r.status_code, 400)

    def test_20_perms_clone(self):
        """权限复制：ops → viewer 后 viewer 获得订单写权限；reset 恢复；admin 不可为目标。"""
        n_res = len(self.c.get("/api/rbac/perms").get_json()["resources"])
        r = self.c.post("/api/rbac/perms/clone", json={"src": "ops", "dst": "viewer"})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(r.get_json()["saved"], n_res * 2)  # 全部资源 × 读写
        self.assertTrue(rbacmod._can("viewer", "orders", "write"))
        self.assertFalse(rbacmod._can("viewer", "finance", "read"))  # 继承了 ops 的禁区
        self.c.post("/api/rbac/perms/reset", json={"role": "viewer"})
        self.assertFalse(rbacmod._can("viewer", "orders", "write"))
        self.assertTrue(rbacmod._can("viewer", "finance", "read"))
        self.assertEqual(self.c.post("/api/rbac/perms/clone",
                                     json={"src": "ops", "dst": "admin"}).status_code, 400)
        self.assertEqual(self.c.post("/api/rbac/perms/clone",
                                     json={"src": "ops", "dst": "ops"}).status_code, 400)

    def test_21_online_tracking_and_user_search(self):
        """在线状态：有请求的用户被标记在线；用户列表支持关键字搜索。"""
        self.c.get("/api/rbac/stats")  # admin 产生活跃记录
        rows = self.c.get("/api/rbac/users").get_json()["rows"]
        admin_row = next(r for r in rows if r["username"] == "admin")
        self.assertTrue(admin_row["online"])
        st = self.c.get("/api/rbac/stats").get_json()
        self.assertGreaterEqual(st["online_n"], 1)
        # 从未活跃的种子账号不在线
        fin_row = next(r for r in rows if r["username"] == "fin1")
        self.assertFalse(fin_row["online"])
        # 关键字搜索（按用户名/姓名模糊匹配）
        rows = self.c.get("/api/rbac/users?kw=fin1").get_json()["rows"]
        self.assertEqual([r["username"] for r in rows], ["fin1"])
        rows = self.c.get("/api/rbac/users?kw=不存在的人").get_json()["rows"]
        self.assertEqual(rows, [])

    def test_22_login_logs_export_and_range(self):
        """登录历史 CSV 导出与时间范围筛选。"""
        r = self.c.get("/api/rbac/login_logs/export?result=0")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.content_type)
        body = r.get_data(as_text=True)
        self.assertIn("用户名", body)
        self.assertIn("失败", body)
        d = self.c.get("/api/rbac/login_logs?rng=1h").get_json()
        self.assertGreater(d["total"], 0)  # 本轮测试全部发生在 1 小时内
        for row in d["rows"]:
            self.assertGreaterEqual(row["ts"], time.time() - 3600 - 5)

    def test_23_audit_records_user_agent(self):
        """审计记录携带 User-Agent（客户端信息）。"""
        self.c.post("/api/rbac/unlock", json={"username": "nobody"})
        a = q("SELECT * FROM rbac_audits WHERE path='/api/rbac/unlock' "
              "ORDER BY id DESC LIMIT 1", one=True)
        self.assertIsNotNone(a)
        self.assertIn("ua", a)
        self.assertIsInstance(a["ua"], str)

    def test_24_lockout_threshold_follows_policy(self):
        """锁定阈值跟随安全策略：阈值降为 3 时第 3 次失败即锁定。"""
        self.c.post("/api/rbac/policy", json={"policy": {"lock_max_fails": 3, "lock_seconds": 120}})
        self.c.post("/api/rbac/users", json={
            "username": "pol_lock", "password": "Plk123456", "role": "viewer"})
        for i in range(3):
            _, r = self.login_as("pol_lock", f"bad-{i}")
            self.assertEqual(r.status_code, 401)
        _, r = self.login_as("pol_lock", "Plk123456")
        self.assertEqual(r.status_code, 423)  # 第 3 次即触发锁定
        row = q("SELECT * FROM rbac_lockouts WHERE username='pol_lock'", one=True)
        self.assertEqual(row["fail_count"], 3)
        self.assertLessEqual(row["locked_until"], now() + 125)
        # 还原默认策略并解锁，保持环境干净
        self.c.post("/api/rbac/policy", json={"policy": {"lock_max_fails": 5, "lock_seconds": 600}})
        self.c.post("/api/rbac/unlock", json={"username": "pol_lock"})
        _, r = self.login_as("pol_lock", "Plk123456")
        self.assertEqual(r.status_code, 200)


    # ---------- 7. 会话超时 / 新IP告警 / 审计聚合 / 日志保留 ----------
    def test_25_audits_summary(self):
        """审计聚合分析：TOP 用户/路径、方法分布、错误统计。"""
        d = self.c.get("/api/rbac/audits/summary").get_json()
        self.assertTrue(d["ok"])
        self.assertGreater(d["today_n"], 0)
        self.assertIn("admin", [r["k"] for r in d["by_user"]])
        self.assertTrue(all(r["n"] > 0 for r in d["by_path"]))
        self.assertIn("POST", [r["k"] for r in d["by_method"]])
        self.assertGreaterEqual(d["error_n"], 1)  # 前面测试制造过 4xx 写请求
        self.assertGreaterEqual(d["error_rate"], 0)

    def test_26_session_idle_timeout(self):
        """会话空闲超时：策略开启后，超时的会话被强制登出（401）。"""
        c, r = self.login_as("ops1", "ops123456")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(c.get("/api/dashboard").status_code, 200)
        self.c.post("/api/rbac/policy", json={"policy": {"session_timeout": 60}})
        # 伪造"最近活跃在 5 分钟前"
        rbacmod._LAST_SEEN["ops1"] = time.time() - 300
        resp = c.get("/api/dashboard")
        self.assertEqual(resp.status_code, 401)
        self.assertIn("超时", resp.get_json()["msg"])
        # 关闭超时策略后重新登录恢复正常
        self.c.post("/api/rbac/policy", json={"policy": {"session_timeout": 0}})
        c2, r2 = self.login_as("ops1", "ops123456")
        self.assertEqual(c2.get("/api/dashboard").status_code, 200)

    def test_27_new_ip_login_alert(self):
        """新 IP 登录检测：来源 IP 首次出现于账号历史时写入核心告警中心。"""
        self.c.post("/api/rbac/users", json={
            "username": "ipuser", "password": "Ip1234567", "role": "viewer"})
        # 首次登录（127.0.0.1）：无历史，不告警
        _, r = self.login_as("ipuser", "Ip1234567")
        self.assertEqual(r.status_code, 200)
        n0 = q("SELECT COUNT(*) n FROM alerts WHERE atype='rbac_new_ip'", one=True)["n"]
        # 同 IP 再登录：不告警
        self.login_as("ipuser", "Ip1234567")
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='rbac_new_ip'",
                           one=True)["n"], n0)
        # 换新 IP（X-Forwarded-For）登录：告警 +1
        c = self.app.test_client()
        r = c.post("/api/rbac/login", json={"username": "ipuser", "password": "Ip1234567"},
                   headers={"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(r.status_code, 200)
        n1 = q("SELECT COUNT(*) n FROM alerts WHERE atype='rbac_new_ip'", one=True)["n"]
        self.assertEqual(n1, n0 + 1)
        a = q("SELECT * FROM alerts WHERE atype='rbac_new_ip' ORDER BY id DESC LIMIT 1", one=True)
        self.assertIn("ipuser", a["title"])
        self.assertIn("203.0.113.9", a["detail"])
        self.assertEqual(a["status"], "OPEN")

    def test_28_retention_cleanup_job(self):
        """定时清理任务按策略保留天数删除过期审计/登录历史。"""
        old_ts = now() - 40 * 86400
        aid = x("INSERT INTO rbac_audits(ts,user,role,method,path,status,ip,sensitive,detail,ua) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (old_ts, "olduser", "viewer", "POST", "/api/old", 200, "1.2.3.4", 0, "", ""))
        lid = x("INSERT INTO rbac_login_logs(ts,username,ip,success,reason) VALUES(?,?,?,?,?)",
                (old_ts, "olduser", "1.2.3.4", 1, "旧记录"))
        rbacmod._job_cleanup()  # 默认保留 30 天 → 40 天前的记录被清
        self.assertIsNone(q("SELECT 1 FROM rbac_audits WHERE id=?", (aid,), one=True))
        self.assertIsNone(q("SELECT 1 FROM rbac_login_logs WHERE id=?", (lid,), one=True))
        # 保留天数校验范围（7-365）
        r = self.c.post("/api/rbac/policy", json={"policy": {"retention_days": 400}})
        self.assertEqual(r.get_json()["policy"]["retention_days"], 365)
        self.c.post("/api/rbac/policy", json={"policy": {"retention_days": 30}})

    def test_28b_users_batch_ops(self):
        """批量启用/停用/解锁：admin 与当前账号被跳过，非法 op 拒绝。"""
        ids = []
        for i in (1, 2):
            self.c.post("/api/rbac/users", json={
                "username": f"batch{i}", "password": "Bat123456", "role": "viewer"})
            ids.append(q("SELECT id FROM rbac_users WHERE username=?",
                         (f"batch{i}",), one=True)["id"])
        admin_id = q("SELECT id FROM rbac_users WHERE username='admin'", one=True)["id"]
        r = self.c.post("/api/rbac/users/batch", json={"op": "disable", "ids": ids + [admin_id]})
        d = r.get_json()
        self.assertEqual((d["done"], d["skipped"]), (2, 1))  # admin 被跳过
        for uid in ids:
            self.assertEqual(q("SELECT enabled FROM rbac_users WHERE id=?",
                               (uid,), one=True)["enabled"], 0)
        self.assertEqual(q("SELECT enabled FROM rbac_users WHERE id=?",
                           (admin_id,), one=True)["enabled"], 1)
        r = self.c.post("/api/rbac/users/batch", json={"op": "enable", "ids": ids})
        self.assertEqual(r.get_json()["done"], 2)
        self.assertEqual(q("SELECT enabled FROM rbac_users WHERE id=?",
                           (ids[0],), one=True)["enabled"], 1)
        # 批量解锁：先制造锁定再解除
        for i in range(5):
            self.login_as("batch1", f"bad-{i}")
        self.assertGreater(rbacmod._lock_state("batch1")["locked_remain"], 0)
        self.c.post("/api/rbac/users/batch", json={"op": "unlock", "ids": ids})
        self.assertEqual(rbacmod._lock_state("batch1")["locked_remain"], 0)
        # 参数校验
        self.assertEqual(self.c.post("/api/rbac/users/batch",
                                     json={"op": "drop", "ids": ids}).status_code, 400)
        self.assertEqual(self.c.post("/api/rbac/users/batch",
                                     json={"op": "enable", "ids": []}).status_code, 400)

    def test_29_dynamic_resources_export_and_clear(self):
        """动态资源进矩阵、用户导出 CSV、admin 清空审计日志（收尾用例）。"""
        # 已加载模块（含其他插件模块）都应出现在权限矩阵资源列表中
        mod_keys = {m["key"] for m in self.c.get("/api/modules").get_json()["rows"]}
        res_keys = {r["key"] for r in self.c.get("/api/rbac/perms").get_json()["resources"]}
        self.assertTrue(mod_keys.issubset(res_keys),
                        f"缺少动态资源: {mod_keys - res_keys}")
        # 动态模块默认：viewer 可读不可写
        dyn = mod_keys - {k for k, _ in rbacmod.RESOURCES}
        for k in dyn:
            self.assertTrue(rbacmod._can("viewer", k, "read"))
            self.assertFalse(rbacmod._can("viewer", k, "write"))
        # 用户列表导出
        r = self.c.get("/api/rbac/users/export")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.content_type)
        self.assertIn("admin", r.get_data(as_text=True))
        # 只读角色不能清空审计
        view_c, _ = self.login_as("view1", "view123456")
        self.assertEqual(view_c.post("/api/rbac/audits/clear").status_code, 403)
        # admin 清空审计日志；清空动作自身随后被钩子记录
        n_before = q("SELECT COUNT(*) n FROM rbac_audits", one=True)["n"]
        self.assertGreater(n_before, 0)
        r = self.c.post("/api/rbac/audits/clear")
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(r.get_json()["cleared"], n_before)
        left = q("SELECT * FROM rbac_audits")
        self.assertLessEqual(len(left), 2)
        self.assertIn("/api/rbac/audits/clear", [a["path"] for a in left])


if __name__ == "__main__":
    unittest.main()
