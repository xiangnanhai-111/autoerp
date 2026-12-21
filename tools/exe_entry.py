"""桌面启动器（编译成 exe 用）。

打包命令见 tools/build_exe.py。运行逻辑与 launcher.py 一致：
- 端口已在监听 → 直接开浏览器，不再起第二个进程
- 未监听 → 后台拉起 backend/run.py（pythonw，无控制台），等就绪后开浏览器
失败时弹系统消息框并写日志，避免"双击没反应"。

项目根目录取 ERP_HOME 环境变量，缺省用打包时写入的路径。
"""
import ctypes
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

DEFAULT_ROOT = r"D:\铺货工具"
# 打包后的 exe 里 sys.executable 指向 exe 自己，拿不到解释器路径，
# 所以把 pythonw 绝对路径写死在编译期（可用 ERP_PYTHONW 覆盖）。
DEFAULT_PYTHONW = r"C:\Users\21156\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe"
HOST, PORT = "127.0.0.1", 8000
URL = f"http://{HOST}:{PORT}"
READY_TIMEOUT = 45
ADMIN_PASS = "admin123"


def root() -> Path:
    return Path(os.environ.get("ERP_HOME") or DEFAULT_ROOT)


def log(msg: str):
    try:
        d = root() / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "launcher.log", "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [exe] {msg}\n")
    except Exception:
        pass


def alert(msg: str):
    """无控制台环境下，用系统消息框告知失败原因。"""
    try:
        ctypes.windll.user32.MessageBoxW(None, msg, "跃航 ERP", 0x10)
    except Exception:
        pass


def port_open(timeout=0.6) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((HOST, PORT)) == 0


def pythonw():
    """定位无控制台的解释器。

    必须返回真实存在的 pythonw.exe：退回 sys.executable 会让 exe 把自己当解释器
    再拉起一遍，形成无限递归（服务永远起不来，只看到一堆同名进程）。
    """
    me = Path(sys.executable).resolve()
    cands = [os.environ.get("ERP_PYTHONW"), DEFAULT_PYTHONW,
             str(root() / "runtime" / "pythonw.exe")]
    for c in cands:
        if not c:
            continue
        p = Path(c)
        if p.exists() and p.resolve() != me:
            return str(p)
    return None


def open_browser():
    """ERP_NO_OPEN=1 时只起服务不开页面（自动化验证用）。"""
    if os.environ.get("ERP_NO_OPEN") == "1":
        log("ERP_NO_OPEN=1，跳过打开浏览器")
        return
    webbrowser.open(URL)


def main():
    r = root()
    backend = r / "backend"
    if not (backend / "run.py").exists():
        log(f"项目路径无效: {backend}")
        alert(f"找不到项目：{backend}\n请确认 D 盘项目目录未被移动。")
        return 1

    pyw = pythonw()
    if not pyw:
        exc = sys.executable
        log(f"找不到 pythonw.exe（当前解释器 {exc}）")
        alert("找不到 Python 运行环境（pythonw.exe）。\n"
              "请重装 Python，或设置环境变量 ERP_PYTHONW 指向 pythonw.exe。")
        return 1

    if port_open():
        log("服务已在运行，直接打开页面")
        open_browser()
        return 0

    log(f"服务未运行，启动 backend/run.py（解释器 {pyw}）")
    env = dict(os.environ)
    env["ERP_ADMIN_PASS"] = ADMIN_PASS
    env.pop("ERP_NO_SCHED", None)
    logs = r / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    out = open(logs / "server.log", "ab")
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x08000000          # DETACHED_PROCESS | CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen([pyw, "run.py"], cwd=str(backend), env=env,
                                stdout=out, stderr=subprocess.STDOUT, creationflags=flags)
    except Exception as e:
        log(f"拉起失败 {type(e).__name__}: {e}")
        alert(f"启动失败：{e}")
        return 1
    log(f"已拉起 pid={proc.pid}，等待就绪")

    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        if port_open():
            log("就绪，打开页面")
            time.sleep(0.4)
            open_browser()
            return 0
        if proc.poll() is not None:
            log(f"进程提前退出 {proc.returncode}")
            alert("服务启动失败，详情见 logs\\server.log")
            return 1
        time.sleep(0.5)

    log(f"{READY_TIMEOUT}s 未就绪")
    alert("服务启动超时，详情见 logs\\launcher.log")
    return 1


if __name__ == "__main__":
    sys.exit(main())
