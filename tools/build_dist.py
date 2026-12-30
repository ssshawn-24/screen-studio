#!/usr/bin/env python3
"""build_dist —— 出一个能直接发给别人的 Windows 包。

产物：

    dist/screen-studio/             one-folder 目录，整个拷走就能用
    dist/screen-studio.zip          同一个目录的压缩包（发给别人用的就是它）
    dist/screen-studio/bin/         ffmpeg.exe / ffprobe.exe（随包分发）

三条设计决定：

1. **one-folder 而不是 one-file**。one-file 每次启动都要把 ~200 MB 解到临时目录，
   冷启动 3~5 s；one-folder 直接跑，且用户能看到 bin/ffmpeg.exe。
2. **同一个 exe 兼作解释器**。界面里的录制/渲染都是 subprocess 起 `tools/*.py`，
   打包后 `sys.executable` 是 exe 自己，跑不了 .py。`app/launcher.py` 留了
   `--run <脚本>` 入口（runpy 执行），`app/jobs.py` 的 `tool_cmd()` 负责拼这条命令。
3. **ffmpeg 塞进 bin/ 并加到 PATH 最前面**，不污染用户已有的 PATH，也不要求装。

用法：
    python tools/build_dist.py              # 完整包（含 ffmpeg，约 200 MB）
    python tools/build_dist.py --no-ffmpeg  # 瘦包（要求目标机 PATH 里有 ffmpeg）
    python tools/build_dist.py --keep-build # 保留 build/ 便于排查
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP_NAME = "screen-studio"

LAUNCH_CMD = """@echo off
rem screen-studio 启动入口：双击即可。关闭这个黑窗口即停止服务。
cd /d "%~dp0"
start "" "%~dp0{exe}"
echo.
echo  界面会在浏览器里自动打开；本窗口可以关掉。
timeout /t 3 >nul
"""


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def check_tools() -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise SystemExit("缺 PyInstaller：python -m pip install pyinstaller")
    for exe in ("ffmpeg", "ffprobe"):
        if not shutil.which(exe):
            raise SystemExit(f"PATH 里找不到 {exe}（用 --no-ffmpeg 可以跳过打包它）")


def clean() -> None:
    for p in (DIST, ROOT / "build", ROOT / f"{APP_NAME}.spec"):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        elif p.exists():
            p.unlink()


def run_pyinstaller() -> Path:
    """跑 PyInstaller，返回 one-folder 目录。"""
    sep = ";"                                  # Windows 的 --add-data 分隔符
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir", "--console",
        "--name", APP_NAME,
        "--distpath", str(DIST),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
        # 界面与工具脚本作为数据带上：它们是运行时被 runpy/subprocess 读的，
        # 不是 import 进来的，PyInstaller 的依赖分析看不见。
        "--add-data", f"{ROOT / 'app'}{sep}app",
        "--add-data", f"{ROOT / 'tools'}{sep}tools",
        "--add-data", f"{ROOT / 'README.md'}{sep}.",
        "--add-data", f"{ROOT / 'LICENSE'}{sep}.",
        # server.py / jobs.py 会 import 这些（editor -> autozoom -> numpy），
        # 但 tools 里的 PIL 是 runpy 时才用到的，必须显式声明。
        "--hidden-import", "numpy",
        # tools/*.py 是 --add-data 的数据文件，PyInstaller 不做依赖分析，
        # 它们用到的标准库子模块必须逐个点名，否则打包版到 import 就崩
        # （ssr_capture.py 的 `from ctypes import wintypes` 就是这样漏掉的）。
        "--hidden-import", "ctypes.wintypes",
        "--hidden-import", "PIL.Image",
        "--hidden-import", "PIL.ImageDraw",
        "--hidden-import", "PIL.ImageFilter",
        "--hidden-import", "audio",
        "--hidden-import", "cursorfx",
        "--hidden-import", "encoders",
        "--hidden-import", "render",
        "--hidden-import", "gpu_render",
        "--hidden-import", "autozoom",
        str(ROOT / "app" / "launcher.py"),
    ]
    log("PyInstaller …")
    r = subprocess.run(args, cwd=str(ROOT))
    if r.returncode != 0:
        raise SystemExit(f"PyInstaller 失败（rc={r.returncode}）")
    out = DIST / APP_NAME
    if not (out / f"{APP_NAME}.exe").is_file():
        raise SystemExit(f"没找到 {out / (APP_NAME + '.exe')}")
    return out


def copy_ffmpeg(out: Path) -> None:
    bindir = out / "bin"
    bindir.mkdir(exist_ok=True)
    for exe in ("ffmpeg", "ffprobe"):
        src = shutil.which(exe)
        if not src:
            raise SystemExit(f"PATH 里找不到 {exe}")
        shutil.copy2(src, bindir / f"{exe}.exe")
        log(f"bin/{exe}.exe  {os.path.getsize(bindir / (exe + '.exe')) / 1048576:.0f} MiB")


def write_launcher(out: Path) -> None:
    cmd = out / "启动.cmd"
    cmd.write_text(LAUNCH_CMD.format(exe=f"{APP_NAME}.exe"), encoding="gbk")
    log(f"写入 {cmd.name}")


def make_zip(out: Path) -> Path:
    zpath = DIST / f"{APP_NAME}.zip"
    log("压缩 …")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in out.rglob("*"):
            if p.is_file():
                z.write(p, Path(APP_NAME) / p.relative_to(out))
    return zpath


def smoke(out: Path) -> None:
    """最低限度的自检：exe 能当解释器跑 tools 脚本、能起服务。"""
    exe = out / f"{APP_NAME}.exe"
    log("自检: --run tools/verify_proj.py")
    r = subprocess.run([str(exe), "--run", str(out / "_internal" / "tools" / "verify_proj.py"),
                        "--help"], capture_output=True, text=True, errors="replace", timeout=120)
    print((r.stdout or "").strip().splitlines()[0] if r.stdout else "")
    if r.returncode != 0:
        print(r.stderr[-800:], file=sys.stderr)
        raise SystemExit("打包版跑不了 tools 脚本（--run 分发失败）")

    log("自检: 起服务并请求 /")
    import socket
    import time
    import urllib.request
    port = 18765
    proc = subprocess.Popen([str(exe), str(port)], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    try:
        for _ in range(60):
            time.sleep(0.5)
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                if proc.poll() is not None:
                    print((proc.stdout.read() if proc.stdout else "")[-800:], file=sys.stderr)
                    raise SystemExit("打包版服务没起来")
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read()
        log(f"首页 {len(body)} 字节 … OK")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-ffmpeg", action="store_true", help="不内置 ffmpeg（要求目标机有）")
    ap.add_argument("--keep-build", action="store_true")
    ap.add_argument("--no-zip", action="store_true")
    ap.add_argument("--no-smoke", action="store_true")
    a = ap.parse_args()

    if not a.no_ffmpeg:
        check_tools()
    clean()
    out = run_pyinstaller()
    if not a.no_ffmpeg:
        copy_ffmpeg(out)
    write_launcher(out)
    if not a.no_smoke:
        smoke(out)
    size = sum(p.stat().st_size for p in out.rglob("*") if p.is_file()) / 1048576
    log(f"目录 {out}  {size:.0f} MiB")
    if not a.no_zip:
        z = make_zip(out)
        log(f"压缩包 {z}  {z.stat().st_size / 1048576:.0f} MiB")
    if not a.keep_build:
        shutil.rmtree(ROOT / "build", ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
