"""在桌面生成「跃航 ERP」入口 + 开机自启，完全不依赖 COM。

为什么不是 .lnk：合法的 .lnk 必须有 LinkTargetIDList，而它只能由 Shell API 生成，
Shell API 走 COM，本环境的安全策略禁止 COM 实例化。手写 LNK（Header+LinkInfo+StringData）
虽然格式自洽，但 Explorer 不认，双击报"没有应用程序与此操作的指定文件有关联"。

改用两件套，都是纯文本、零依赖、Windows 原生支持：
1) 桌面 `铺货系统.url`：自定义图标 + 点击直接打开固定网址
2) 启动文件夹 `铺货系统自启.bat`：登录时静默拉起服务，保证上面的网址永远可用

用法：python tools/make_desktop_entry.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYW = Path(sys.executable).with_name("pythonw.exe")
LAUNCHER = ROOT / "tools" / "launcher.py"
ICON = ROOT / "tools" / "erp.ico"
URL = "http://127.0.0.1:8000/"

HOME = Path(os.path.expanduser("~"))
DESKTOP = HOME / "Desktop"
STARTUP = HOME / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"

OLD_LNK = ("铺货系统.lnk", "test_erp.lnk")


def write_text_ansi(path: Path, text: str):
    """.url / .bat 由系统按本地代码页读取，必须用 mbcs（中文环境即 GBK）落盘。"""
    path.write_bytes(text.replace("\n", "\r\n").encode("mbcs", "replace"))


def main():
    for p, label in ((PYW, "pythonw.exe"), (LAUNCHER, "launcher.py"), (ICON, "erp.ico")):
        if not p.exists():
            print(f"缺失 {label}: {p}")
            return 1
    for d in (DESKTOP, STARTUP):
        if not d.exists():
            print(f"目录不存在: {d}")
            return 1

    # 1) 清掉之前尝试生成的、Explorer 不认的 lnk
    for name in OLD_LNK:
        p = DESKTOP / name
        if p.exists():
            p.unlink()
            print(f"已删除无效快捷方式: {name}")

    # 2) 桌面入口：自定义图标 + 直接打开固定网址
    url_file = DESKTOP / "跃航 ERP.url"
    write_text_ansi(url_file, f"""\
[InternetShortcut]
URL={URL}
IconFile={ICON}
IconIndex=0
""")
    print(f"已创建 {url_file}")

    # 3) 登录自启：静默起服务（--no-open 不弹浏览器）
    startup = STARTUP / "跃航 ERP自启.bat"
    write_text_ansi(startup, f"""\
@echo off
start "" "{PYW}" "{LAUNCHER}" --no-open
""")
    print(f"已创建 {startup}")

    # 4) 项目内手动启动入口（自启失效时兜底）
    manual = ROOT / "启动铺货系统.bat"
    write_text_ansi(manual, f"""\
@echo off
start "" "{PYW}" "{LAUNCHER}"
""")
    print(f"已创建 {manual}")

    print(f"\n固定网址: {URL}")
    print("桌面图标: 跃航 ERP.url（双击即打开）")
    print("开机自启: 已放入启动文件夹，登录后服务自动在后台运行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
