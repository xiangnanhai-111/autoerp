"""把 tools/exe_entry.py 编译成带图标的「铺货系统.exe」。

产物：build/dist/ERPLauncher.exe → 复制到项目根目录和桌面，改名 铺货系统.exe。
注意 --icon 必须给绝对路径：PyInstaller 会把相对路径解析到 --specpath 目录下。

用法：python tools/build_exe.py
"""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ICON = ROOT / "tools" / "erp.ico"
ENTRY = ROOT / "tools" / "exe_entry.py"
BUILD = ROOT / "build"
EXE_NAME = "ERPLauncher"
TARGETS = [ROOT / "铺货系统.exe", Path.home() / "Desktop" / "铺货系统.exe"]


def main():
    if not ICON.exists():
        print(f"缺少图标: {ICON}")
        return 1

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile", "--noconsole",
        "--icon", str(ICON),
        "--name", EXE_NAME,
        "--distpath", str(BUILD / "dist"),
        "--workpath", str(BUILD / "work"),
        "--specpath", str(BUILD),
        "--noconfirm",
        str(ENTRY),
    ]
    print("开始编译…")
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        print(f"编译失败，退出码 {r.returncode}")
        return r.returncode

    built = BUILD / "dist" / f"{EXE_NAME}.exe"
    if not built.exists():
        print("编译结束但未找到产物")
        return 1
    for t in TARGETS:
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built, t)
        print(f"已部署 {t}（{t.stat().st_size // 1024 // 1024} MB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
