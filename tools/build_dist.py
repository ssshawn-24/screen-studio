#!/usr/bin/env python3
"""build_dist —— 出一个能直接发给别人的 Windows 包。

产物：

    dist/screen-studio/             one-folder 目录，整个拷走就能用
    dist/screen-studio.zip          同一个目录的压缩包（发给别人用的就是它）
    dist/screen-studio/bin/         ffmpeg.exe / ffprobe.exe（随包分发）
    启动.cmd / 浏览器模式.cmd        双击入口（桌面窗口 / 浏览器兜底）
    WebView2 依赖说明.txt           桌面窗口的运行前提

四条设计决定：

1. **one-folder 而不是 one-file**。one-file 每次启动都要把 ~200 MB 解到临时目录，
   冷启动 3~5 s；one-folder 直接跑，且用户能看到 bin/ffmpeg.exe。
2. **同一个 exe 兼作解释器**。界面里的录制/渲染都是 subprocess 起 `tools/*.py`，
   打包后 `sys.executable` 是 exe 自己，跑不了 .py。`app/launcher.py` 留了
   `--run <脚本>` 入口（runpy 执行），`app/jobs.py` 的 `tool_cmd()` 负责拼这条命令。
3. **ffmpeg 塞进 bin/ 并加到 PATH 最前面**，不污染用户已有的 PATH，也不要求装。
4. **桌面窗口用系统 WebView2（Edge 内核），不打包 Chromium**。pywebview 只是
   一层薄绑定（pythonnet + 两个 WebView2 DLL，几 MB），比 Electron 小两个数量级；
   代价是目标机要有 WebView2 运行时，所以包里额外放一份依赖说明，并且保留
   `--browser` 那条零依赖的浏览器路径作为兜底。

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
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP_NAME = "screen-studio"

LAUNCH_CMD = """@echo off
rem screen-studio 桌面版：双击即可进入编辑器窗口；关掉窗口即退出（录制会被正常收尾）。
cd /d "%~dp0"
start "" "%~dp0{exe}"
"""

BROWSER_CMD = """@echo off
rem 兜底入口：没有 WebView2 运行时 / 桌面窗口打不开时用这个。
rem 起的是同一个本地服务 + 同一个界面，只是用默认浏览器打开。
cd /d "%~dp0"
start "" "%~dp0{exe}" --browser
"""

WEBVIEW2_NOTE = """screen-studio 桌面版 —— 运行前提与兜底方式
=====================================================

1. 双击 screen-studio.exe（或「启动.cmd」）直接进编辑器窗口：
   没有地址栏、任务栏有自己的图标，不会在浏览器里开标签页。

2. 桌面窗口用的是系统自带的 WebView2 运行时（Edge 内核），不是打包进去的浏览器。
   Win11 和装了新版 Edge 的 Win10 一般已经自带。如果打开时弹出
   「未检测到 WebView2 运行时」，装一次即可（免费、约 1 分钟）：
       https://developer.microsoft.com/microsoft-edge/webview2/
   选 "Evergreen Bootstrapper"（x64）下载安装，然后重新双击即可。

3. 兜底：双击「浏览器模式.cmd」。
   它起的是同一个本地服务、同一个界面，只是交给默认浏览器打开，功能完全一致，
   不依赖 WebView2。命令行等价形式：

       screen-studio.exe --browser            # 浏览器版
       screen-studio.exe --browser 9000       # 指定端口（被占用会自动往后挪）
       screen-studio.exe --serve  9000        # 只起服务，不开界面（排查用）

4. 关闭窗口 = 退出程序：后台服务和正在进行的录制会一起结束，
   录制中的项目会正常封完文件（不会留下半截视频和孤儿 ffmpeg 进程）。

5. 启动失败不会"白屏给你看"：会弹窗写原因，同时追加到 exe 旁边的
   desktop-error.log。第一次运行被 SmartScreen 拦一次属正常（包未签名），
   点「更多信息 → 仍要运行」。
"""


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def check_tools(require_ffmpeg: bool = True) -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise SystemExit("缺 PyInstaller：python -m pip install pyinstaller")
    try:
        import webview  # noqa: F401
    except ImportError:
        raise SystemExit("缺 pywebview（桌面窗口要用）：python -m pip install pywebview")
    try:
        from webview.platforms import winforms  # noqa: F401
    except Exception as e:                      # noqa: BLE001
        raise SystemExit(f"pywebview 的 Windows 后端不可用（pythonnet）：{e}")
    if require_ffmpeg:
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
    icon = ROOT / "app" / "web" / "icon.ico"    # 任务栏/标题栏图标（app/web 会被整目录带上）
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir", "--windowed",
        "--name", APP_NAME,
        "--distpath", str(DIST),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
    ]
    if icon.is_file():
        args += ["--icon", str(icon)]
    args += [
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
        # 桌面窗口：pywebview 的平台后端是 initialize() 里 importlib 动态导入的，
        # 静态分析看不到，必须点名；pythonnet / clr_loader / webview 还各自带
        # 原生 DLL（Python.Runtime.dll、ClrLoader.dll、WebView2 互操作 DLL），
        # 要用 --collect-all 才不会被漏掉。
        "--hidden-import", "clr",
        "--hidden-import", "webview.platforms.winforms",
        "--hidden-import", "webview.platforms.edgechromium",
        "--collect-all", "webview",
        "--collect-all", "pythonnet",
        "--collect-all", "clr_loader",
        # pkg_resources 会把 setuptools 的 vendor 数据（一个 .txt）拖进包里，并在
        # 启动时由 runtime hook 读它；本工程运行时根本不用 pkg_resources，
        # 排除掉既省体积，也避免这类"只有打包后才读得到的文本数据"出幺蛾子。
        "--exclude-module", "pkg_resources",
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
    """两个双击入口 + 一份 WebView2 说明（桌面窗口的运行前提）。

    说明文件用 .md 而不是 .txt：纯文本、UTF-8 BOM（记事本认得），
    .txt 在某些装了文档加密/DLP 客户端的机器上会被落盘加密成不可读的乱码。
    """
    for name, tpl, enc in (("启动.cmd", LAUNCH_CMD, "gbk"),
                           ("浏览器模式.cmd", BROWSER_CMD, "gbk"),
                           ("WebView2 依赖说明.md", WEBVIEW2_NOTE, "utf-8-sig")):
        p = out / name
        p.write_text(tpl.format(exe=f"{APP_NAME}.exe") if "{exe}" in tpl else tpl, encoding=enc)
        log(f"写入 {name}")


def make_zip(out: Path) -> Path:
    zpath = DIST / f"{APP_NAME}.zip"
    log("压缩 …")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in out.rglob("*"):
            if p.is_file():
                z.write(p, Path(APP_NAME) / p.relative_to(out))
    return zpath


def smoke(out: Path) -> None:
    """最低限度的自检：exe 能当解释器、能 import 桌面窗口依赖、能起服务。"""
    exe = out / f"{APP_NAME}.exe"
    log("自检: --run tools/verify_proj.py")
    r = subprocess.run([str(exe), "--run", str(out / "_internal" / "tools" / "verify_proj.py"),
                        "--help"], capture_output=True, text=True, errors="replace", timeout=120)
    print((r.stdout or "").strip().splitlines()[0] if r.stdout else "")
    if r.returncode != 0:
        print(r.stderr[-800:], file=sys.stderr)
        raise SystemExit("打包版跑不了 tools 脚本（--run 分发失败）")

    # 桌面窗口能不能用，取决于冻结包里 pywebview + pythonnet + WebView2 DLL 是否齐全。
    # 这一条只能在打包产物里验（开发环境 import 得到，不代表包里带上了）。
    log("自检: 冻结包 import webview / pythonnet")
    tmp = Path(tempfile.mkdtemp(prefix="ss-smoke-"))
    try:
        probe = tmp / "probe_desktop.py"
        probe.write_text(
            "import webview\n"
            "from webview.platforms import winforms\n"
            "import clr_loader, pythonnet\n"
            "print('desktop deps ok')\n",
            encoding="utf-8")
        r = subprocess.run([str(exe), "--run", str(probe)], capture_output=True,
                           text=True, errors="replace", timeout=180)
        if "desktop deps ok" in (r.stdout or ""):
            log("   desktop deps OK")
        else:
            # 只警告不中断：浏览器模式不依赖这些东西，包本身仍然可用。
            log("   !!! 桌面窗口依赖自检未通过（浏览器模式不受影响）：")
            print((r.stdout or "")[-800:], file=sys.stderr)
            print((r.stderr or "")[-800:], file=sys.stderr)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    log("自检: 起服务并请求 /")
    import socket
    import time
    import urllib.request
    port = 18765
    proc = subprocess.Popen([str(exe), "--serve", str(port)], stdout=subprocess.PIPE,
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

    check_tools(require_ffmpeg=not a.no_ffmpeg)
    # 重打包时保留 dist/screen-studio/recordings/ 里的历史录制，避免误删用户录像
    rec_src = DIST / APP_NAME / "recordings"
    rec_bak = None
    if rec_src.is_dir() and any(rec_src.iterdir()):
        rec_bak = ROOT / ".build_rec_bak"
        if rec_bak.exists():
            shutil.rmtree(rec_bak, ignore_errors=True)
        shutil.move(str(rec_src), str(rec_bak))
        log(f"暂存已有录像目录 -> {rec_bak}")
    try:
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
    finally:
        if rec_bak and rec_bak.is_dir():
            dst = DIST / APP_NAME / "recordings"
            if (DIST / APP_NAME).is_dir() and not dst.exists():
                shutil.move(str(rec_bak), str(dst))
                log(f"已恢复录像目录 -> {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
