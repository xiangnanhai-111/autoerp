"""用户与审计（RBAC）：多用户账号、角色权限矩阵、操作审计与登录安全。

在"不修改任何核心/共享文件"的前提下实现（见 MODULE_SPEC），关键设计：

1. 扩展登录
   核心 before_request 守卫只放行 /api/login。本模块利用 Blueprint.record_once
   （create_app 内 register_blueprint 时触发，早于核心守卫的注册时机）向 app 前置
   挂载 rbac_login_gate：
   - POST /api/rbac/login 可匿名访问，按用户表（pbkdf2_hmac 哈希）验证多用户登录；
   - POST /api/login 且用户名非 admin 时转交用户表验证，使原登录框直接支持多用户；
     admin/admin123 仍由核心逻辑处理，保证 100% 兼容（test_e2e 不受影响）。
2. 权限拦截范围
   因不能改核心文件，后端强制拦截目前仅对本模块自身接口实施（bp.before_request
   按"角色 × 资源 × 动作"校验 read/write）；其他模块由前端通过 GET /api/rbac/can
   与 GET /api/rbac/me 返回的权限表控制按钮/导航显隐。
   【待办 TODO】全局后端强拦截：待核心 HOOKS 机制增加 "before_request" 事件后，
   将本模块 _can() 校验下沉到核心守卫统一执行，列入下一迭代。
3. 操作审计
   HOOKS={"after_request": _audit_after} 自动记录所有 /api/* 写操作
   （POST/PUT/DELETE）：时间/用户/角色/方法/路径/状态码/IP/敏感标记；
   请求体中键名含 "pass" 的字段一律脱敏为 ***，登录接口只记用户名不记密码。
   敏感操作 = DELETE 方法 / 规则修改 / 改价应用 / 权限矩阵修改 / 重置密码。
4. 登录安全
   同一用户名连续 N 次失败锁定 M 分钟（默认 5 次 / 10 分钟，内存 _FAILS +
   rbac_lockouts 表双记录，锁定到期自动清零）；全部登录尝试（成功/失败/锁定/停用）
   写入 rbac_login_logs；来源 IP 首次出现于账号历史时向核心告警中心（alerts 表，
   规范允许的写入点）生成 rbac_new_ip 告警。
5. 安全策略（settings.rbac_policy，权限页可视化编辑，保存立即生效）
   密码最短长度/必须含数字/必须含字母、锁定阈值与时长、会话空闲超时
   （由登录网关对全部 /api/* 强制执行）、审计与登录历史保留天数（定时任务清理）。

内置角色：admin（全部权限，代码级兜底放行）/ ops 运营（订单/库存/采购）/
finance 财务（财务对账）/ viewer 只读（全模块只读）。
演示账号：admin/admin123、ops1/ops123456、fin1/fin123456、view1/view123456。
"""
import csv
import hashlib
import hmac
import io
import json
import re
import secrets
import time

from flask import Blueprint, Response, g, jsonify, request, session

from ..db import get_setting, log_event, now, q, set_setting, x

MODULE = {"key": "rbac", "label": "用户与审计", "icon": "🔐", "order": 15}

# ---------------- 常量 ----------------
ROLES = {"admin": "管理员", "ops": "运营", "finance": "财务", "viewer": "只读"}
ROLE_DESC = {
    "admin": "全部模块读写，用户/权限/审计管理，不可停用或删除",
    "ops": "订单履约、库存中心、采购管理读写；总览与 AI 决策只读",
    "finance": "财务对账读写；经营总览只读",
    "viewer": "全部模块只读，不能执行任何写操作",
}
# 资源 = 模块 key（核心页面 + 本模块），权限矩阵的列维度
RESOURCES = [
    ("dash", "经营总览"), ("orders", "订单履约"), ("inventory", "库存中心"),
    ("purchases", "采购管理"), ("finance", "财务对账"), ("ai", "AI 决策"),
    ("settings", "系统设置"), ("rbac", "用户与审计"),
]
ACTIONS = ("read", "write")

LOCK_MAX_FAILS = 5          # 连续失败次数上限（默认值，可被安全策略覆盖）
LOCK_SECONDS = 600          # 锁定时长（秒，默认值，可被安全策略覆盖）
PBKDF2_ITERS = 120_000      # pbkdf2_hmac 迭代次数
AUDIT_KEEP = 5000           # 审计日志最多保留条数
ONLINE_WINDOW = 300         # 最近 N 秒内有请求视为"在线"
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")

# 安全策略（存 settings 表，key=rbac_policy，可在权限页调整，缺省用以下默认值）
DEFAULT_POLICY = {
    "min_len": 6,           # 密码最短长度
    "require_digit": 0,     # 密码必须包含数字
    "require_letter": 0,    # 密码必须包含字母
    "lock_max_fails": LOCK_MAX_FAILS,
    "lock_seconds": LOCK_SECONDS,
    "session_timeout": 0,   # 会话空闲超时（秒），0 = 不限制
    "retention_days": 30,   # 审计/登录历史保留天数（定时任务清理）
}

# 内存态登录失败计数：username -> {"n": 次数, "until": 锁定截止时间戳}
_FAILS = {}
# 内存态活跃时间：username -> 最近一次 /api/* 请求时间戳（在线状态展示用）
_LAST_SEEN = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS rbac_users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE, pass_hash TEXT, salt TEXT,
  name TEXT, role TEXT DEFAULT 'viewer', enabled INTEGER DEFAULT 1,
  created_at REAL, last_login_at REAL, must_change_pw INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS rbac_perms(
  id INTEGER PRIMARY KEY, role TEXT, resource TEXT, action TEXT, allowed INTEGER DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rbac_perms_key ON rbac_perms(role, resource, action);
CREATE TABLE IF NOT EXISTS rbac_audits(
  id INTEGER PRIMARY KEY, ts REAL, user TEXT, role TEXT, method TEXT, path TEXT,
  status INTEGER, ip TEXT, sensitive INTEGER DEFAULT 0, detail TEXT DEFAULT '',
  ua TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_rbac_audits_ts ON rbac_audits(ts);
CREATE INDEX IF NOT EXISTS idx_rbac_audits_user ON rbac_audits(user);
CREATE TABLE IF NOT EXISTS rbac_login_logs(
  id INTEGER PRIMARY KEY, ts REAL, username TEXT, ip TEXT, success INTEGER, reason TEXT);
CREATE INDEX IF NOT EXISTS idx_rbac_login_ts ON rbac_login_logs(ts);
CREATE TABLE IF NOT EXISTS rbac_lockouts(
  username TEXT PRIMARY KEY, fail_count INTEGER DEFAULT 0,
  locked_until REAL DEFAULT 0, updated_at REAL);
"""

bp = Blueprint("m_rbac", __name__, url_prefix="/api/rbac")


# ---------------- 密码哈希（pbkdf2_hmac，不可逆） ----------------
def _hash_pw(password, salt_hex):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), PBKDF2_ITERS
    ).hex()


def _verify_pw(password, salt_hex, stored_hash):
    try:
        return hmac.compare_digest(_hash_pw(password, salt_hex), stored_hash or "")
    except Exception:
        return False


def _create_user(username, password, name, role, enabled=1, must_change=0):
    salt = secrets.token_hex(16)
    return x(
        "INSERT INTO rbac_users(username,pass_hash,salt,name,role,enabled,created_at,must_change_pw) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (username, _hash_pw(password, salt), salt, name, role, enabled, now(), int(must_change)),
    )


# ---------------- 通用小工具 ----------------
def _fmt(ts):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def _midnight():
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def _client_ip():
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or request.remote_addr or "-"


def _role():
    """当前会话角色。核心 /api/login 只写 user=admin，无 role，按 admin 兼容处理。"""
    if not session.get("user"):
        return None
    return session.get("role") or ("admin" if session.get("user") == "admin" else "viewer")


def _can(role, resource, action):
    """权限判定：admin 代码级放行；其余按 rbac_perms 表。"""
    if role == "admin":
        return True
    if not role:
        return False
    r = q("SELECT allowed FROM rbac_perms WHERE role=? AND resource=? AND action=?",
          (role, resource, action), one=True)
    return bool(r and r["allowed"])


def _dyn_resources():
    """动态资源发现：其他插件模块（wms/crm/...）自动进入权限矩阵。"""
    try:
        from flask import current_app
        known = {k for k, _ in RESOURCES}
        return [(m["key"], m.get("label", m["key"]))
                for m in (current_app.config.get("MODULES") or [])
                if m.get("key") and m["key"] not in known]
    except Exception:
        return []


def _all_resources():
    return RESOURCES + _dyn_resources()


def _sync_dynamic_perms():
    """为新发现的模块补默认权限行：所有角色可读，仅 admin 可写（矩阵中可再调整）。"""
    for key, _ in _dyn_resources():
        if not q("SELECT 1 FROM rbac_perms WHERE resource=? LIMIT 1", (key,), one=True):
            for role in ROLES:
                _upsert_perm(role, key, "read", 1)
                _upsert_perm(role, key, "write", 1 if role == "admin" else 0)


def _perm_map(role):
    return {res: {"read": _can(role, res, "read"), "write": _can(role, res, "write")}
            for res, _ in _all_resources()}


# ---------------- 安全策略（settings 表持久化，缺省用默认值） ----------------
def _policy():
    p = dict(DEFAULT_POLICY)
    saved = get_setting("rbac_policy", {}) or {}
    if isinstance(saved, dict):
        p.update({k: saved[k] for k in DEFAULT_POLICY if k in saved})
    return p


def _pw_check(pw):
    """按当前安全策略校验密码强度，返回 None 表示通过，否则返回错误信息。"""
    p = _policy()
    if len(pw or "") < int(p["min_len"]):
        return f"密码至少 {int(p['min_len'])} 位"
    if int(p.get("require_digit") or 0) and not any(c.isdigit() for c in pw):
        return "密码必须包含数字"
    if int(p.get("require_letter") or 0) and not any(c.isalpha() for c in pw):
        return "密码必须包含字母"
    return None


# ---------------- 登录失败锁定（内存 + 表 双记录） ----------------
def _lock_state(username):
    """返回 {"fails": n, "locked_remain": 剩余秒}；锁定到期自动清零。"""
    st = _FAILS.get(username)
    if st is None:
        row = q("SELECT fail_count, locked_until FROM rbac_lockouts WHERE username=?",
                (username,), one=True)
        if not row:
            return {"fails": 0, "locked_remain": 0}
        st = {"n": row["fail_count"] or 0, "until": row["locked_until"] or 0}
        _FAILS[username] = st  # 进程重启后从表恢复
    until = st.get("until", 0)
    if until and until <= now():
        _clear_fails(username)
        return {"fails": 0, "locked_remain": 0}
    remain = int(until - now()) if until > now() else 0
    return {"fails": st.get("n", 0), "locked_remain": remain}


def _record_fail(username):
    p = _policy()
    st = _FAILS.setdefault(username, {"n": 0, "until": 0})
    st["n"] += 1
    if st["n"] >= int(p["lock_max_fails"]):
        st["until"] = now() + int(p["lock_seconds"])
    x("INSERT INTO rbac_lockouts(username,fail_count,locked_until,updated_at) VALUES(?,?,?,?) "
      "ON CONFLICT(username) DO UPDATE SET fail_count=excluded.fail_count, "
      "locked_until=excluded.locked_until, updated_at=excluded.updated_at",
      (username, st["n"], st["until"], now()))
    return st["n"]


def _clear_fails(username):
    _FAILS.pop(username, None)
    x("DELETE FROM rbac_lockouts WHERE username=?", (username,))


def _log_login(username, ip, success, reason):
    x("INSERT INTO rbac_login_logs(ts,username,ip,success,reason) VALUES(?,?,?,?,?)",
      (now(), username, ip, int(success), reason))


# ---------------- 登录主流程（/api/rbac/login 及非 admin 的 /api/login 共用） ----------------
def _do_login():
    d = request.get_json(silent=True) or {}
    uname = (d.get("username") or "").strip()
    pw = d.get("password") or ""
    ip = _client_ip()
    if not uname or not pw:
        return jsonify(ok=False, msg="请输入用户名和密码"), 400

    lock = _lock_state(uname)
    if lock["locked_remain"] > 0:
        _log_login(uname, ip, 0, f"账号锁定中（剩余 {lock['locked_remain']} 秒）")
        return jsonify(ok=False, locked=True,
                       msg=f"连续失败次数过多，账号已锁定，请 {lock['locked_remain']} 秒后再试"), 423

    u = q("SELECT * FROM rbac_users WHERE username=?", (uname,), one=True)
    if not u or not _verify_pw(pw, u["salt"], u["pass_hash"]):
        p = _policy()
        maxf, lmin = int(p["lock_max_fails"]), int(p["lock_seconds"]) // 60
        n = _record_fail(uname)
        left = maxf - n
        if n >= maxf:
            msg = f"连续 {maxf} 次失败，账号已锁定 {lmin} 分钟"
        elif left <= 2:
            msg = f"用户名或密码错误（再错 {left} 次将锁定 {lmin} 分钟）"
        else:
            msg = "用户名或密码错误"
        _log_login(uname, ip, 0, "用户名或密码错误")
        g.rbac_login_logged = True
        return jsonify(ok=False, msg=msg), 401

    if not u["enabled"]:
        _log_login(uname, ip, 0, "账号已停用")
        g.rbac_login_logged = True
        return jsonify(ok=False, msg="账号已停用，请联系管理员"), 403

    _clear_fails(uname)
    session["user"] = u["username"]
    session["role"] = u["role"]
    session["uid"] = u["id"]
    must_change = bool(u.get("must_change_pw"))
    session["must_change"] = must_change
    x("UPDATE rbac_users SET last_login_at=? WHERE id=?", (now(), u["id"]))
    # 新 IP 登录检测：历史成功登录中从未出现过的来源 IP → 写入核心告警中心
    prev = q("SELECT COUNT(*) n FROM rbac_login_logs WHERE username=? AND success=1",
             (uname,), one=True)["n"]
    if prev > 0 and not q("SELECT 1 FROM rbac_login_logs WHERE username=? AND success=1 AND ip=? LIMIT 1",
                          (uname, ip), one=True):
        x("INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,?,?,?,?,?)",
          (now(), "MED", "rbac_new_ip", f"用户 {uname} 从新 IP 登录",
           f"IP {ip} 首次出现在该账号的登录历史中，请确认是否本人操作", "OPEN"))
        log_event("warn", f"用户 {uname} 从新 IP {ip} 登录，已生成告警")
    _log_login(uname, ip, 1, "登录成功")
    _LAST_SEEN[uname] = now()
    g.rbac_login_logged = True
    return jsonify(ok=True, user=u["username"], role=u["role"],
                   role_label=ROLES.get(u["role"], u["role"]), name=u["name"],
                   must_change=must_change)


@bp.record_once
def _install_login_gate(state):
    """注册蓝图时（早于核心 auth_guard 的注册）向 app 挂前置钩子，放行多用户登录。"""
    app = state.app

    def rbac_login_gate():
        # 1) 会话空闲超时（策略开启时对全部 /api/* 生效，登录接口除外）
        if (request.path.startswith("/api/") and session.get("user")
                and request.path not in ("/api/login", "/api/rbac/login")):
            tmo = int(_policy().get("session_timeout") or 0)
            if tmo > 0:
                seen = _LAST_SEEN.get(session.get("user"), 0)
                if seen and now() - seen > tmo:
                    uname = session.get("user")
                    session.clear()
                    log_event("system", f"用户 {uname} 会话空闲超时，已自动登出")
                    return jsonify(ok=False, msg="会话空闲超时，请重新登录"), 401
        # 2) 多用户登录放行
        if request.method != "POST":
            return None
        if request.path == "/api/rbac/login":
            return _do_login()
        if request.path == "/api/login":
            # 全部账号（含 admin）统一走用户表验证——核心不再有任何内置账号（P1：无后门）
            return _do_login()
        return None

    app.before_request(rbac_login_gate)


# ---------------- 本模块接口的强制权限拦截 ----------------
_OPEN_PATHS = {"/api/rbac/login", "/api/rbac/logout", "/api/rbac/me",
               "/api/rbac/can", "/api/rbac/change_password"}


@bp.before_request
def _rbac_guard():
    p = request.path
    if p in _OPEN_PATHS:
        return None
    role = _role()
    if role is None:
        return None  # 未登录由核心全局守卫返回 401
    act = "read" if request.method in ("GET", "HEAD", "OPTIONS") else "write"
    if not _can(role, "rbac", act):
        return jsonify(ok=False, msg=f"当前角色（{ROLES.get(role, role)}）无用户与审计模块的{('读取' if act == 'read' else '写')}权限"), 403
    return None


# ---------------- 会话类接口 ----------------
@bp.post("/login")
def login():
    # 正常情况下由 rbac_login_gate 提前接管；保留路由以保证 URL 显式存在
    return _do_login()


@bp.post("/logout")
def logout():
    user = session.get("user")
    session.clear()
    if user:
        log_event("system", f"用户 {user} 退出登录")
    return jsonify(ok=True)


@bp.get("/me")
def me():
    user = session.get("user")
    role = _role()
    _sync_dynamic_perms()
    u = q("SELECT id,username,name,role,enabled,last_login_at FROM rbac_users WHERE username=?",
          (user,), one=True)
    return jsonify(ok=True, user=user, role=role,
                   role_label=ROLES.get(role, role or "-"),
                   name=(u["name"] if u else user),
                   last_login=_fmt(u["last_login_at"]) if u else "-",
                   perms=_perm_map(role))


@bp.get("/can")
def can():
    res = request.args.get("res", "")
    act = request.args.get("act", "read")
    role = _role()
    if act not in ACTIONS:
        return jsonify(ok=False, msg="act 只能为 read/write"), 400
    return jsonify(ok=True, role=role, res=res, act=act, allowed=_can(role, res, act))


@bp.post("/change_password")
def change_password():
    """当前登录用户修改自己的密码（需验证旧密码）。"""
    d = request.json or {}
    old, new = d.get("old") or "", d.get("new") or ""
    u = q("SELECT * FROM rbac_users WHERE username=?", (session.get("user"),), one=True)
    if not u:
        return jsonify(ok=False, msg="当前会话用户不在用户表中"), 400
    if not _verify_pw(old, u["salt"], u["pass_hash"]):
        return jsonify(ok=False, msg="旧密码不正确"), 400
    err = _pw_check(new)
    if err:
        return jsonify(ok=False, msg=err), 400
    if new == old:
        return jsonify(ok=False, msg="新密码不能与旧密码相同"), 400
    salt = secrets.token_hex(16)
    x("UPDATE rbac_users SET pass_hash=?, salt=?, must_change_pw=0 WHERE id=?",
      (_hash_pw(new, salt), salt, u["id"]))
    session["must_change"] = False
    log_event("system", f"用户 {u['username']} 修改了自己的密码")
    return jsonify(ok=True)


# ---------------- 用户管理 ----------------
@bp.get("/users")
def users_list():
    kw = (request.args.get("kw") or "").strip()
    where, args = "1=1", []
    if kw:
        where, args = "(username LIKE ? OR name LIKE ?)", [f"%{kw}%", f"%{kw}%"]
    rows = q(f"SELECT id,username,name,role,enabled,created_at,last_login_at "
             f"FROM rbac_users WHERE {where} ORDER BY id", args)
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["last_login"] = _fmt(r["last_login_at"])
        r["role_label"] = ROLES.get(r["role"], r["role"])
        seen = _LAST_SEEN.get(r["username"], 0)
        r["online"] = bool(seen and now() - seen < ONLINE_WINDOW)
        r["last_seen"] = _fmt(seen) if seen else "-"
        r.update(_lock_state(r["username"]))
    return jsonify(ok=True, rows=rows,
                   roles=[{"key": k, "label": v, "desc": ROLE_DESC.get(k, "")} for k, v in ROLES.items()])


@bp.get("/users/export")
def users_export():
    rows = q("SELECT * FROM rbac_users ORDER BY id")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ID", "用户名", "姓名", "角色", "状态", "最近登录", "创建时间"])
    for r in rows:
        w.writerow([r["id"], r["username"], r["name"], ROLES.get(r["role"], r["role"]),
                    "启用" if r["enabled"] else "停用",
                    _fmt(r["last_login_at"]), _fmt(r["created_at"])])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=rbac_users.csv"})


@bp.post("/users")
def user_create():
    d = request.json or {}
    uname = (d.get("username") or "").strip()
    pw = d.get("password") or ""
    name = (d.get("name") or "").strip() or uname
    role = d.get("role") or "viewer"
    if not USERNAME_RE.match(uname):
        return jsonify(ok=False, msg="用户名需为 2-32 位字母/数字/_-."), 400
    err = _pw_check(pw)
    if err:
        return jsonify(ok=False, msg=err), 400
    if role not in ROLES:
        return jsonify(ok=False, msg=f"角色必须是 {'/'.join(ROLES)}"), 400
    if q("SELECT 1 FROM rbac_users WHERE username=?", (uname,), one=True):
        return jsonify(ok=False, msg="用户名已存在"), 400
    uid = _create_user(uname, pw, name, role)
    log_event("system", f"新建用户 {uname}（{ROLES[role]}），操作人 {session.get('user')}")
    return jsonify(ok=True, id=uid)


@bp.post("/users/<int:uid>")
def user_update(uid):
    d = request.json or {}
    u = q("SELECT * FROM rbac_users WHERE id=?", (uid,), one=True)
    if not u:
        return jsonify(ok=False, msg="用户不存在"), 404
    name = (d.get("name") or "").strip() or u["name"]
    role = d.get("role") or u["role"]
    if role not in ROLES:
        return jsonify(ok=False, msg=f"角色必须是 {'/'.join(ROLES)}"), 400
    if u["username"] == "admin" and role != "admin":
        return jsonify(ok=False, msg="内置 admin 的角色不可变更"), 400
    x("UPDATE rbac_users SET name=?, role=? WHERE id=?", (name, role, uid))
    log_event("system", f"用户 {u['username']} 资料更新为 {name}/{ROLES[role]}，操作人 {session.get('user')}")
    return jsonify(ok=True)


@bp.post("/users/<int:uid>/toggle")
def user_toggle(uid):
    u = q("SELECT * FROM rbac_users WHERE id=?", (uid,), one=True)
    if not u:
        return jsonify(ok=False, msg="用户不存在"), 404
    if u["username"] == "admin":
        return jsonify(ok=False, msg="内置 admin 不可停用"), 400
    x("UPDATE rbac_users SET enabled=1-enabled WHERE id=?", (uid,))
    log_event("system", f"用户 {u['username']} 已{'停用' if u['enabled'] else '启用'}，操作人 {session.get('user')}")
    return jsonify(ok=True, enabled=0 if u["enabled"] else 1)


@bp.post("/users/<int:uid>/reset_password")
def user_reset_password(uid):
    d = request.json or {}
    pw = d.get("password") or ""
    u = q("SELECT * FROM rbac_users WHERE id=?", (uid,), one=True)
    if not u:
        return jsonify(ok=False, msg="用户不存在"), 404
    err = _pw_check(pw)
    if err:
        return jsonify(ok=False, msg=err), 400
    salt = secrets.token_hex(16)
    # 管理员代重置的密码视为临时密码：该用户下次登录强制改密
    x("UPDATE rbac_users SET pass_hash=?, salt=?, must_change_pw=1 WHERE id=?",
      (_hash_pw(pw, salt), salt, uid))
    _clear_fails(u["username"])  # 重置密码同时解除锁定
    log_event("system", f"用户 {u['username']} 密码已重置，操作人 {session.get('user')}")
    return jsonify(ok=True)


@bp.delete("/users/<int:uid>")
def user_delete(uid):
    u = q("SELECT * FROM rbac_users WHERE id=?", (uid,), one=True)
    if not u:
        return jsonify(ok=False, msg="用户不存在"), 404
    if u["username"] == "admin":
        return jsonify(ok=False, msg="内置 admin 不可删除"), 400
    if uid == session.get("uid"):
        return jsonify(ok=False, msg="不能删除当前登录账号"), 400
    x("DELETE FROM rbac_users WHERE id=?", (uid,))
    _clear_fails(u["username"])
    log_event("system", f"用户 {u['username']} 已删除，操作人 {session.get('user')}")
    return jsonify(ok=True)


@bp.post("/users/batch")
def users_batch():
    """批量启用/停用/解锁（内置 admin 与当前登录账号自动跳过）。"""
    d = request.json or {}
    op = d.get("op")
    ids = d.get("ids") or []
    if op not in ("enable", "disable", "unlock"):
        return jsonify(ok=False, msg="op 只能为 enable/disable/unlock"), 400
    if not isinstance(ids, list) or not ids:
        return jsonify(ok=False, msg="缺少 ids"), 400
    done, skipped = 0, 0
    for uid in ids[:100]:
        u = q("SELECT * FROM rbac_users WHERE id=?", (uid,), one=True)
        if not u or u["username"] == "admin" or (op == "disable" and uid == session.get("uid")):
            skipped += 1
            continue
        if op == "enable":
            x("UPDATE rbac_users SET enabled=1 WHERE id=?", (uid,))
        elif op == "disable":
            x("UPDATE rbac_users SET enabled=0 WHERE id=?", (uid,))
        else:
            _clear_fails(u["username"])
        done += 1
    op_label = {"enable": "启用", "disable": "停用", "unlock": "解锁"}[op]
    log_event("system", f"批量{op_label} {done} 个用户（跳过 {skipped}），操作人 {session.get('user')}")
    return jsonify(ok=True, done=done, skipped=skipped)


@bp.post("/unlock")
def unlock():
    uname = ((request.json or {}).get("username") or "").strip()
    if not uname:
        return jsonify(ok=False, msg="缺少 username"), 400
    _clear_fails(uname)
    log_event("system", f"账号 {uname} 已手动解锁，操作人 {session.get('user')}")
    return jsonify(ok=True)


# ---------------- 权限矩阵 ----------------
def _default_matrix():
    """内置角色默认权限：admin 全读写 / ops 订单库存采购 / finance 财务 / viewer 只读。"""
    ops_rw, ops_r = {"orders", "inventory", "purchases"}, {"dash", "ai"}
    fin_rw, fin_r = {"finance"}, {"dash"}
    rows = []
    for res, _ in RESOURCES:
        rows.append(("admin", res, "read", 1))
        rows.append(("admin", res, "write", 1))
        rows.append(("viewer", res, "read", 1))
        rows.append(("viewer", res, "write", 0))
        rows.append(("ops", res, "read", 1 if res in (ops_rw | ops_r) else 0))
        rows.append(("ops", res, "write", 1 if res in ops_rw else 0))
        rows.append(("finance", res, "read", 1 if res in (fin_rw | fin_r) else 0))
        rows.append(("finance", res, "write", 1 if res in fin_rw else 0))
    return rows


def _upsert_perm(role, resource, action, allowed):
    x("INSERT INTO rbac_perms(role,resource,action,allowed) VALUES(?,?,?,?) "
      "ON CONFLICT(role,resource,action) DO UPDATE SET allowed=excluded.allowed",
      (role, resource, action, int(bool(allowed))))


@bp.get("/perms")
def perms_get():
    _sync_dynamic_perms()
    rows = q("SELECT role,resource,action,allowed FROM rbac_perms ORDER BY role,resource,action")
    return jsonify(ok=True, rows=rows,
                   roles=[{"key": k, "label": v, "desc": ROLE_DESC.get(k, "")} for k, v in ROLES.items()],
                   resources=[{"key": k, "label": v} for k, v in _all_resources()])


@bp.post("/perms")
def perms_save():
    items = (request.json or {}).get("perms") or []
    res_keys = {k for k, _ in _all_resources()}
    saved = 0
    for it in items:
        role, res, act = it.get("role"), it.get("resource"), it.get("action")
        if role == "admin":
            continue  # 管理员权限不可被削减
        if role not in ROLES or res not in res_keys or act not in ACTIONS:
            continue
        _upsert_perm(role, res, act, it.get("allowed"))
        saved += 1
    log_event("system", f"权限矩阵更新 {saved} 项，操作人 {session.get('user')}")
    return jsonify(ok=True, saved=saved)


@bp.post("/perms/reset")
def perms_reset():
    """将某角色（或全部角色）恢复为内置默认权限。"""
    role = ((request.json or {}).get("role") or "").strip()
    if role and role not in ROLES:
        return jsonify(ok=False, msg="未知角色"), 400
    n = 0
    for r, res, act, allowed in _default_matrix():
        if role and r != role:
            continue
        _upsert_perm(r, res, act, allowed)
        n += 1
    log_event("system", f"权限矩阵恢复默认（{ROLES.get(role, '全部角色')}），操作人 {session.get('user')}")
    return jsonify(ok=True, saved=n)


@bp.post("/perms/clone")
def perms_clone():
    """把 src 角色的权限完整复制给 dst 角色（快速配置相似角色）。"""
    d = request.json or {}
    src, dst = d.get("src"), d.get("dst")
    if src not in ROLES or dst not in ROLES:
        return jsonify(ok=False, msg="未知角色"), 400
    if dst == "admin":
        return jsonify(ok=False, msg="admin 权限固定为全权，不可被覆盖"), 400
    if src == dst:
        return jsonify(ok=False, msg="源角色与目标角色相同"), 400
    n = 0
    for res, _ in _all_resources():
        for act in ACTIONS:
            _upsert_perm(dst, res, act, 1 if _can(src, res, act) else 0)
            n += 1
    log_event("system", f"权限复制 {src} → {dst}（{n} 项），操作人 {session.get('user')}")
    return jsonify(ok=True, saved=n)


# ---------------- 登录安全策略 ----------------
@bp.get("/policy")
def policy_get():
    return jsonify(ok=True, policy=_policy(), defaults=DEFAULT_POLICY)


@bp.post("/policy")
def policy_save():
    d = (request.json or {}).get("policy") or {}
    p = _policy()
    try:
        if "min_len" in d:
            p["min_len"] = max(4, min(64, int(d["min_len"])))
        if "require_digit" in d:
            p["require_digit"] = 1 if d["require_digit"] else 0
        if "require_letter" in d:
            p["require_letter"] = 1 if d["require_letter"] else 0
        if "lock_max_fails" in d:
            p["lock_max_fails"] = max(3, min(20, int(d["lock_max_fails"])))
        if "lock_seconds" in d:
            p["lock_seconds"] = max(60, min(86400, int(d["lock_seconds"])))
        if "session_timeout" in d:
            p["session_timeout"] = max(0, min(28800, int(d["session_timeout"])))
        if "retention_days" in d:
            p["retention_days"] = max(7, min(365, int(d["retention_days"])))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="策略参数必须是数字"), 400
    set_setting("rbac_policy", p)
    log_event("system", f"登录安全策略更新为 {json.dumps(p, ensure_ascii=False)}，操作人 {session.get('user')}")
    return jsonify(ok=True, policy=p)


# ---------------- 审计日志 ----------------
def _audit_filters():
    f_user = (request.args.get("user") or "").strip()
    f_path = (request.args.get("path") or "").strip()
    f_sens = request.args.get("sensitive") == "1"
    rng = request.args.get("rng") or ""
    where, args = ["1=1"], []
    if f_user:
        where.append("user LIKE ?")
        args.append(f"%{f_user}%")
    if f_path:
        where.append("path LIKE ?")
        args.append(f"%{f_path}%")
    if f_sens:
        where.append("sensitive=1")
    since = {"today": _midnight(), "1h": now() - 3600, "24h": now() - 86400}.get(rng)
    if since:
        where.append("ts>=?")
        args.append(since)
    return " AND ".join(where), args


@bp.get("/audits")
def audits_list():
    where, args = _audit_filters()
    page = max(1, int(request.args.get("page", 1) or 1))
    size = 20
    total = q(f"SELECT COUNT(*) n FROM rbac_audits WHERE {where}", args, one=True)["n"]
    rows = q(f"SELECT * FROM rbac_audits WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
             args + [size, (page - 1) * size])
    for r in rows:
        r["time"] = _fmt(r["ts"])
    return jsonify(ok=True, rows=rows, total=total, page=page, size=size)


@bp.get("/audits/summary")
def audits_summary():
    """今日操作聚合分析：TOP 用户 / TOP 路径 / 方法分布 / 错误请求 / 环比昨日。"""
    day0 = _midnight()
    day_1 = day0 - 86400
    by_user = q("SELECT user k, COUNT(*) n FROM rbac_audits WHERE ts>=? "
                "GROUP BY user ORDER BY n DESC LIMIT 5", (day0,))
    by_path = q("SELECT path k, COUNT(*) n FROM rbac_audits WHERE ts>=? "
                "GROUP BY path ORDER BY n DESC LIMIT 5", (day0,))
    by_method = q("SELECT method k, COUNT(*) n FROM rbac_audits WHERE ts>=? "
                  "GROUP BY method ORDER BY n DESC", (day0,))
    today_n = q("SELECT COUNT(*) n FROM rbac_audits WHERE ts>=?", (day0,), one=True)["n"]
    yesterday_n = q("SELECT COUNT(*) n FROM rbac_audits WHERE ts>=? AND ts<?",
                    (day_1, day0), one=True)["n"]
    error_n = q("SELECT COUNT(*) n FROM rbac_audits WHERE ts>=? AND status>=400",
                (day0,), one=True)["n"]
    return jsonify(ok=True, by_user=by_user, by_path=by_path, by_method=by_method,
                   today_n=today_n, yesterday_n=yesterday_n, error_n=error_n,
                   error_rate=round(error_n * 100.0 / today_n, 1) if today_n else 0.0)


@bp.post("/audits/clear")
def audits_clear():
    """清空审计日志（仅 admin，属敏感维护操作，本次清空动作自身仍会被审计）。"""
    if _role() != "admin":
        return jsonify(ok=False, msg="仅管理员可清空审计日志"), 403
    n = q("SELECT COUNT(*) n FROM rbac_audits", one=True)["n"]
    x("DELETE FROM rbac_audits")
    log_event("system", f"审计日志已清空（{n} 条），操作人 {session.get('user')}")
    return jsonify(ok=True, cleared=n)


@bp.get("/audits/export")
def audits_export():
    where, args = _audit_filters()
    rows = q(f"SELECT * FROM rbac_audits WHERE {where} ORDER BY id DESC LIMIT 2000", args)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["时间", "用户", "角色", "方法", "路径", "状态码", "IP", "敏感", "详情"])
    for r in rows:
        w.writerow([_fmt(r["ts"]), r["user"], r["role"], r["method"], r["path"],
                    r["status"], r["ip"], "是" if r["sensitive"] else "", r["detail"]])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",  # BOM 便于 Excel 识别中文
                    headers={"Content-Disposition": "attachment; filename=rbac_audits.csv"})


# ---------------- 登录历史 ----------------
def _login_filters():
    f_user = (request.args.get("user") or "").strip()
    result = request.args.get("result") or ""  # "" / "1" / "0"
    rng = request.args.get("rng") or ""
    where, args = ["1=1"], []
    if f_user:
        where.append("username LIKE ?")
        args.append(f"%{f_user}%")
    if result in ("0", "1"):
        where.append("success=?")
        args.append(int(result))
    since = {"today": _midnight(), "1h": now() - 3600, "24h": now() - 86400}.get(rng)
    if since:
        where.append("ts>=?")
        args.append(since)
    return " AND ".join(where), args


@bp.get("/login_logs")
def login_logs():
    where, args = _login_filters()
    page = max(1, int(request.args.get("page", 1) or 1))
    size = 20
    total = q(f"SELECT COUNT(*) n FROM rbac_login_logs WHERE {where}", args, one=True)["n"]
    rows = q(f"SELECT * FROM rbac_login_logs WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
             args + [size, (page - 1) * size])
    for r in rows:
        r["time"] = _fmt(r["ts"])
    return jsonify(ok=True, rows=rows, total=total, page=page, size=size)


@bp.get("/login_logs/export")
def login_logs_export():
    where, args = _login_filters()
    rows = q(f"SELECT * FROM rbac_login_logs WHERE {where} ORDER BY id DESC LIMIT 2000", args)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["时间", "用户名", "IP", "结果", "说明"])
    for r in rows:
        w.writerow([_fmt(r["ts"]), r["username"], r["ip"],
                    "成功" if r["success"] else "失败", r["reason"]])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=rbac_login_logs.csv"})


# ---------------- 统计卡片 ----------------
def _hour_series(table, extra_where="1=1"):
    since = now() - 24 * 3600
    rows = q(f"SELECT CAST((ts-?)/3600 AS INT) h, COUNT(*) n FROM {table} "
             f"WHERE ts>=? AND {extra_where} GROUP BY h", (since, since))
    s = [0] * 24
    for r in rows:
        if 0 <= r["h"] < 24:
            s[r["h"]] = r["n"]
    return s


@bp.get("/stats")
def stats():
    day0 = _midnight()
    users_total = q("SELECT COUNT(*) n FROM rbac_users", one=True)["n"]
    users_enabled = q("SELECT COUNT(*) n FROM rbac_users WHERE enabled=1", one=True)["n"]
    ops_today = q("SELECT COUNT(*) n FROM rbac_audits WHERE ts>=?", (day0,), one=True)["n"]
    sens_today = q("SELECT COUNT(*) n FROM rbac_audits WHERE ts>=? AND sensitive=1", (day0,), one=True)["n"]
    fail_today = q("SELECT COUNT(*) n FROM rbac_login_logs WHERE ts>=? AND success=0", (day0,), one=True)["n"]
    locked_list = [r for r in q("SELECT username, fail_count, locked_until FROM rbac_lockouts")
                   if (r["locked_until"] or 0) > now()]
    for r in locked_list:
        r["remain"] = int(r["locked_until"] - now())
    top_fail_user = q("SELECT username k, COUNT(*) n FROM rbac_login_logs "
                      "WHERE success=0 AND ts>=? GROUP BY username ORDER BY n DESC LIMIT 5", (day0,))
    top_fail_ip = q("SELECT ip k, COUNT(*) n FROM rbac_login_logs "
                    "WHERE success=0 AND ts>=? GROUP BY ip ORDER BY n DESC LIMIT 5", (day0,))
    online_n = sum(1 for ts in _LAST_SEEN.values() if now() - ts < ONLINE_WINDOW)
    return jsonify(ok=True, users_total=users_total, users_enabled=users_enabled,
                   ops_today=ops_today, sens_today=sens_today, fail_today=fail_today,
                   online_n=online_n,
                   locked_n=len(locked_list), locked_list=locked_list,
                   top_fail_user=top_fail_user, top_fail_ip=top_fail_ip,
                   series_ops=_hour_series("rbac_audits"),
                   series_fail=_hour_series("rbac_login_logs", "success=0"))


# ---------------- 全局权限强拦截（HOOKS.before_request，P0 核心修复） ----------------
# 核心 API 路径段 → 权限资源；插件模块的路径段即模块 key（/api/wms/* → 资源 wms）
_SEG_RESOURCE = {
    "dashboard": "dash", "orders": "orders", "inventory": "inventory",
    "purchases": "purchases", "finance": "finance", "ai": "ai",
    "settings": "settings", "shops": "settings", "rules": "settings", "control": "settings",
}
# 无需权限判定的路径（登录/登出/导航所需模块列表；未登录已由核心守卫拦截）
_GUARD_OPEN = {"/api/login", "/api/logout", "/api/modules"}
# 强制改密期间仍放行的路径（改密/查看自己/退出）
_MUST_CHANGE_OPEN = {"/api/rbac/change_password", "/api/rbac/me", "/api/rbac/logout",
                     "/api/logout", "/api/login", "/api/rbac/login"}
_DYN_SYNCED = False  # 进程内只做一次动态资源默认权限补齐


def _global_guard(req, sess):
    """挂在核心 before_request 上的全局强拦截：
    1) 强制改密：默认/临时密码未改前，除改密相关外全部 403；
    2) 权限矩阵：按「路径段→资源 + 方法→读写」查 rbac_perms，未知资源默认拒绝（deny-by-default）。
    返回 None 放行，返回 Response 短路。"""
    global _DYN_SYNCED
    path = req.path
    if not path.startswith("/api/") or path in _GUARD_OPEN:
        return None
    if not sess.get("user"):
        return None  # 未登录场景由核心 auth_guard 负责 401
    if sess.get("must_change") and path not in _MUST_CHANGE_OPEN:
        return jsonify(ok=False, must_change=True,
                       msg="首次登录须先修改初始密码（安全策略）"), 403
    seg = path.split("/")[2] if path.count("/") >= 2 else ""
    if seg == "rbac":
        return None  # rbac 自身接口由本模块 bp.before_request 强拦截
    role = _role()
    if role == "admin":
        return None
    if not _DYN_SYNCED:
        _sync_dynamic_perms()  # 插件模块首次访问时补默认权限行（读=全员，写=仅 admin）
        _DYN_SYNCED = True
    res = _SEG_RESOURCE.get(seg, seg)
    act = "read" if req.method in ("GET", "HEAD", "OPTIONS") else "write"
    if not _can(role, res, act):
        return jsonify(ok=False, msg=f"当前角色（{ROLES.get(role, role)}）无"
                       f"「{res}」模块的{'读取' if act == 'read' else '写'}权限"), 403
    return None


# ---------------- 操作审计钩子（HOOKS.after_request） ----------------
_SENSITIVE_PATTERNS = ("/rules/", "/apply", "/reset_password", "/rbac/perms")


def _is_sensitive(method, path):
    if method == "DELETE":
        return 1
    return 1 if any(p in path for p in _SENSITIVE_PATTERNS) else 0


def _redact(obj, depth=0):
    """递归脱敏：键名含 pass 的值一律替换为 ***，防止密码落入审计日志。"""
    if depth > 4:
        return "..."
    if isinstance(obj, dict):
        return {k: ("***" if "pass" in str(k).lower() else _redact(v, depth + 1))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, depth + 1) for v in obj[:10]]
    return obj


def _req_detail(req):
    try:
        body = req.get_json(silent=True)
    except Exception:
        body = None
    if isinstance(body, (dict, list)):
        try:
            return json.dumps(_redact(body), ensure_ascii=False)[:200]
        except Exception:
            return ""
    return (req.query_string.decode("utf-8", "ignore") or "")[:120]


def _audit_after(req, resp, sess):
    """核心 HOOKS 回调：记录所有 /api/* 写操作（POST/PUT/DELETE）；顺带维护在线状态。"""
    path = req.path
    if path.startswith("/api/") and sess.get("user"):
        _LAST_SEEN[sess.get("user")] = now()  # 任意 API 请求都刷新"最近活跃"
    if not path.startswith("/api/") or req.method not in ("POST", "PUT", "DELETE"):
        return
    is_login = path in ("/api/login", "/api/rbac/login")
    body = req.get_json(silent=True) if is_login else None
    attempted = body.get("username") if isinstance(body, dict) else None
    user = sess.get("user") or attempted or "匿名"
    role = sess.get("role") or ("admin" if sess.get("user") == "admin" else "-")
    detail = f"用户名={attempted or '-'}" if is_login else _req_detail(req)  # 登录只记用户名，绝不记密码
    ua = (req.headers.get("User-Agent") or "")[:120]
    aid = x("INSERT INTO rbac_audits(ts,user,role,method,path,status,ip,sensitive,detail,ua) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (now(), user, role, req.method, path, resp.status_code, _client_ip(),
             _is_sensitive(req.method, path), detail, ua))
    if aid and aid % 200 == 0:  # 周期性裁剪，避免每次写都执行清理
        x("DELETE FROM rbac_audits WHERE id NOT IN "
          "(SELECT id FROM rbac_audits ORDER BY id DESC LIMIT ?)", (AUDIT_KEEP,))
    # 核心 /api/login（admin 通道）的登录历史在此补记；rbac 通道已在 _do_login 里记录
    if path == "/api/login" and not getattr(g, "rbac_login_logged", False):
        ok = resp.status_code == 200
        _log_login(attempted or "admin", _client_ip(), 1 if ok else 0,
                   "登录成功（核心通道）" if ok else "用户名或密码错误（核心通道）")


HOOKS = {"after_request": _audit_after, "before_request": _global_guard}


# ---------------- 定时任务：审计/登录历史/锁定表清理 ----------------
def _job_cleanup():
    cutoff = now() - int(_policy()["retention_days"]) * 86400
    x("DELETE FROM rbac_audits WHERE ts<?", (cutoff,))
    x("DELETE FROM rbac_login_logs WHERE ts<?", (cutoff,))
    x("DELETE FROM rbac_lockouts WHERE locked_until>0 AND locked_until<?", (now() - 86400,))


JOBS = [("审计日志清理", 3600, _job_cleanup)]


# ---------------- 演示数据（幂等）与轻量迁移 ----------------
def _migrate():
    """旧库补列：rbac_audits.ua（CREATE IF NOT EXISTS 不会为既有表加列）。"""
    try:
        x("ALTER TABLE rbac_audits ADD COLUMN ua TEXT DEFAULT ''")
    except Exception:
        pass  # 列已存在


def seed_demo():
    _migrate()
    if not q("SELECT 1 FROM rbac_users LIMIT 1", one=True):
        # admin 初始密码：优先环境变量 ERP_ADMIN_PASS（部署方自设，视为正式密码）；
        # 未设置则用默认值并标记 must_change_pw，首次登录强制改密（P1：无后门）
        import os as _os
        env_pw = _os.environ.get("ERP_ADMIN_PASS")
        _create_user("admin", env_pw or "admin123", "系统管理员", "admin",
                     must_change=0 if env_pw else 1)
        for uname, pw, name, role in [
            ("ops1", "ops123456", "运营·小李", "ops"),
            ("fin1", "fin123456", "财务·小王", "finance"),
            ("view1", "view123456", "访客·只读", "viewer"),
        ]:
            _create_user(uname, pw, name, role)
        log_event("system", "RBAC 初始化：内置 admin/ops1/fin1/view1 四个演示账号"
                  + ("" if env_pw else "（admin 首次登录须改密）"))
    if not q("SELECT 1 FROM rbac_perms LIMIT 1", one=True):
        for role, res, act, allowed in _default_matrix():
            _upsert_perm(role, res, act, allowed)
        log_event("system", "RBAC 初始化：4 角色 × 8 资源 × 读写 默认权限矩阵")
