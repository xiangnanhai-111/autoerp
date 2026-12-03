"""桌面一键启动器：确保服务在跑，然后打开浏览器。

用 pythonw.exe 运行（无黑窗）。逻辑：
1. 端口已监听 → 说明服务在跑，直接开页面（不会再起第二个进程，避免两个进程抢同一个 SQLite）
2. 未监听 → 后台拉起 backend/run.py，轮询等就绪后开页面
任何失败都写进 logs/launcher.log，双击没反应时看这个文件。
"""
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "launcher.log"
HOST = "127.0.0.1"
PORT = 8000
URL = f"http://{HOST}:{PORT}"
READY_TIMEOUT = 40          # 冷启动要建库+迁移，给足时间
ADMIN_PASS = "admin123"     # 与本机既有库一致，避免首登强制改密弹窗


def log(msg):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def port_open(timeout=0.6):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((HOST, PORT)) == 0


def pythonw():
    """优先用同目录的 pythonw.exe：无控制台窗口。"""
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


def spawn_server():
    env = dict(os.environ)
    env["ERP_ADMIN_PASS"] = ADMIN_PASS
    env.pop("ERP_NO_SCHED", None)          # 需要定时任务（抓单/铺货轮询）
    flags = 0
    if os.name == "nt":
        # DETACHED_PROCESS + CREATE_NO_WINDOW：脱离父进程，关掉启动器也不影响服务
        flags = 0x00000008 | 0x08000000
    out = open(LOG_DIR / "server.log", "ab")
    proc = subprocess.Popen(
        [pythonw(), "run.py"],
        cwd=str(BACKEND),
        env=env,
        stdout=out,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    return proc


def main():
    no_open = "--no-open" in sys.argv or os.environ.get("ERP_NO_OPEN") == "1"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if port_open():
        log(f"服务已在运行，直接打开 {URL}")
        if not no_open:
            webbrowser.open(URL)
        return 0

    log("服务未运行，正在启动 backend/run.py")
    try:
        proc = spawn_server()
    except Exception as e:
        log(f"启动失败：{type(e).__name__}: {e}")
        return 1
    log(f"已拉起进程 pid={proc.pid}，等待就绪…")

    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        if port_open():
            log(f"服务就绪，打开 {URL}")
            time.sleep(0.4)          # 给 Flask 一点时间完成首个请求初始化
            if not no_open:
                webbrowser.open(URL)
            return 0
        if proc.poll() is not None:
            log(f"进程提前退出，退出码 {proc.returncode}，详见 logs/server.log")
            return 1
        time.sleep(0.5)

    log(f"等待 {READY_TIMEOUT}s 仍未就绪，放弃；详见 logs/server.log")
    return 1


if __name__ == "__main__":
    sys.exit(main())
