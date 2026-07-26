import os, importlib, pkgutil
from flask import Flask, send_from_directory, request, jsonify, session
from .db import init_db, db
from .seed import seed
from .api import bp
from .services import scheduler

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def load_modules(app):
    """插件化模块加载：扫描 app/modules/*.py，自动注册 DDL / 蓝图 / 定时任务 / 演示数据 / 钩子。"""
    from . import modules as pkg
    loaded = []
    for m in pkgutil.iter_modules(pkg.__path__):
        try:
            mod = importlib.import_module(f"app.modules.{m.name}")
        except Exception as e:
            app.logger.error(f"模块 {m.name} 加载失败: {e}")
            continue
        if hasattr(mod, "SCHEMA"):
            with db() as c:
                c.executescript(mod.SCHEMA)
        if hasattr(mod, "bp"):
            app.register_blueprint(mod.bp)
        if hasattr(mod, "seed_demo"):
            try:
                mod.seed_demo()
            except Exception as e:
                app.logger.error(f"模块 {m.name} seed 失败: {e}")
        if hasattr(mod, "JOBS"):
            scheduler.EXTRA_JOBS.extend(mod.JOBS)
        if hasattr(mod, "HOOKS"):
            for evt, fn in mod.HOOKS.items():
                app.config.setdefault("MODULE_HOOKS", {}).setdefault(evt, []).append(fn)
        info = dict(getattr(mod, "MODULE", {}) or {})
        info.setdefault("key", m.name)
        info.setdefault("label", m.name)
        info.setdefault("icon", "📦")
        info.setdefault("order", 99)
        info["js"] = os.path.exists(os.path.join(STATIC_DIR, "modules", f"{info['key']}.js"))
        loaded.append(info)
    app.config["MODULES"] = sorted(loaded, key=lambda x: x.get("order", 99))


def create_app(start_scheduler=True):
    app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
    app.secret_key = os.environ.get("ERP_SECRET", "dev-secret-change-me")
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
    init_db()
    seed()
    app.register_blueprint(bp)
    load_modules(app)

    @app.before_request
    def auth_guard():
        p = request.path
        if p.startswith("/api/") and p not in ("/api/login",):
            if not session.get("user"):
                return jsonify(ok=False, msg="未登录"), 401

    @app.after_request
    def run_hooks(resp):
        for fn in app.config.get("MODULE_HOOKS", {}).get("after_request", []):
            try:
                fn(request, resp, session)
            except Exception:
                pass
        return resp

    @app.get("/api/modules")
    def modules_list():
        return jsonify(rows=app.config.get("MODULES", []))

    @app.get("/")
    def index():
        return send_from_directory(STATIC_DIR, "index.html")

    if start_scheduler and os.environ.get("ERP_NO_SCHED") != "1":
        scheduler.start()
    return app
