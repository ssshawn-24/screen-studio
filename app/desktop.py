#!/usr/bin/env python3
"""desktop —— 桌面外壳：pywebview 原生窗口 + 内置本地服务。

窗口里跑的仍然是原来那一套：`server.serve()` 起同一个 HTTP 服务，WebView2（Edge
内核）加载 `app/web/index.html`。差别只是把「浏览器标签页」换成「应用窗口」：
没有地址栏、任务栏有自己的图标和标题、双击 exe 就能进。

浏览器版一直保留（`python app/launcher.py --browser`）：pywebview 没装、WebView2
运行时缺失、或者窗口建不起来时，launcher 会自动退到那条路径——它不依赖任何
第三方包，只要 Python + 一个浏览器。

关窗即收摊，顺序不能反：
1. 录制子进程先优雅停（写 stdin 换行 → ssr_capture 给 ffmpeg 发 q 并写完文件尾），
   超时才 taskkill /T 整棵进程树（ffmpeg 是孙进程，只 kill 直接子进程会留孤儿）；
2. 再关 HTTP 服务，最后进程退出。

启动失败一律弹 Windows 原生消息框（打包版没有控制台可看），同时追加到
`desktop-error.log`，绝不做「窗口开了但是白屏、用户不知道发生了什么」这种事。
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
FROZEN = bool(getattr(sys, "frozen", False))
# 打包后代码在 _internal，日志要落在 exe 旁边：用户找得到，也不要求安装目录可写
DATA_ROOT = Path(sys.executable).resolve().parent if FROZEN else HERE.parent
LOG = DATA_ROOT / "desktop-error.log"

NEEDS_BROWSER = 3          # 窗口层不可用，调用方应回退浏览器方式

# WebView2 运行时在注册表里的四个通道（runtime / beta / dev / canary），
# 与 pywebview 自己的检测口径一致；少一个通道就会把能用的人误判成不能用。
_WEBVIEW2_CLIENTS = (
    r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
    r"Microsoft\EdgeUpdate\Clients\{2CD8A007-E189-409D-A2C8-9AF4EF3C72AA}",
    r"Microsoft\EdgeUpdate\Clients\{0D50BFEC-CD6A-4F9A-964C-C7416E3ACB10}",
    r"Microsoft\EdgeUpdate\Clients\{65C35B14-6C1D-4122-AC46-7148CC9D6497}",
)

BROWSER_HINT = ("浏览器方式仍然可用：\n"
                "  源码运行  python app/launcher.py --browser\n"
                "  打包版    screen-studio.exe --browser")

# 命中这些关键字说明"窗口这一层根本起不来"（不是业务代码的错），应当直接回退浏览器。
_LAYER_FAILURES = ("Python.Runtime", "pythonnet", "clr_loader", "WebView2")


# -- 报错：消息框 + 日志 -------------------------------------------------

def _log(title: str, detail: str = "") -> None:
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {title}\n")
            if detail:
                f.write(detail.rstrip() + "\n")
    except Exception:                           # noqa: BLE001
        pass


def _message_box(text: str, title: str = "screen-studio") -> None:
    """原生消息框：打包版没有控制台，异常不弹窗等于没报。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 | 0x40000)  # ERROR|TOPMOST
    except Exception:                           # noqa: BLE001
        pass


def _fail(title: str, detail: str = "", hint: str = BROWSER_HINT) -> None:
    text = f"{title}\n\n{hint}".strip()
    if detail:
        text += "\n\n技术细节（最后 1500 字）：\n" + detail.strip()[-1500:]
    _log(title, detail)
    print(text, file=sys.stderr, flush=True)
    _show_console()          # 失败时把藏起来的控制台还回来，至少还能看到日志
    _message_box(text)


def _hide_console() -> None:
    """双击 exe 时别留一个黑窗口在桌面上。

    没改成 PyInstaller --windowed 是有原因的：noconsole 构建里 sys.stdout 可能是
    None，`tools/*.py` 子进程的日志就全丢了（界面上看不到采集/渲染进度和报错）。
    保留控制台再把它藏起来，两条路都不吃亏。
    """
    if not FROZEN or sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:                           # noqa: BLE001
        pass


def _show_console() -> None:
    """把 `_hide_console()` 藏起来的控制台还回来（失败/回退浏览器时用）。"""
    if not FROZEN or sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 5)     # SW_SHOW
    except Exception:                           # noqa: BLE001
        pass


# -- 环境探测 ------------------------------------------------------------

def webview2_version() -> str:
    """WebView2 运行时版本；没装返回空串。

    pywebview 自己在 winforms 里也查一遍，但查不到时它只会静默退回老 IE 内核
    （或用空白页），用户看到的是「窗口一片白」——那是最难排查的一种失败。
    所以先自己查，查不到直接退到浏览器模式并说明原因。
    """
    if sys.platform != "win32":
        return ""
    import winreg
    for client in _WEBVIEW2_CLIENTS:
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for prefix in ("", "WOW6432Node\\"):
                try:
                    with winreg.OpenKey(root, "SOFTWARE\\" + prefix + client) as k:
                        ver = winreg.QueryValueEx(k, "pv")[0]
                    if ver:
                        return str(ver)
                except OSError:
                    continue
    return ""


def _window_size() -> tuple[int, int, tuple[int, int]]:
    """窗口尺寸：按屏幕算，但夹在「能放下三栏 + 时间轴」的区间里。"""
    sw = sh = 0
    try:
        import webview
        s = webview.screens[0]
        sw, sh = int(s.width), int(s.height)
    except Exception:                           # noqa: BLE001
        pass
    want_w, want_h = 1280, 820
    if sw > 0 and sh > 0:
        want_w = min(want_w, int(sw * 0.9))
        want_h = min(want_h, int(sh * 0.9))
    # 布局是 250 + 1fr + 280 三栏（index.html 的 grid），1024×680 再小就开始挤
    return max(1040, want_w), max(680, want_h), (1024, 680)


# -- 服务 ---------------------------------------------------------------

def start_server(port: int):
    """起本地服务（后台线程），返回 (httpd, manager, 静态资源目录, server模块)。"""
    sys.path.insert(0, str(HERE))
    import server                            # 延迟导入：--run 分发时不该拉起服务
    httpd = server.serve("127.0.0.1", port)
    threading.Thread(target=httpd.serve_forever, name="httpd", daemon=True).start()
    return httpd, server.MGR, server.WEB, server


def stop_server(httpd, mgr, srv=None, timeout: float = 12.0) -> None:
    """关窗收摊：先撤全局热键、收采集进程，再关服务。缺一个就是孤儿。"""
    if srv is not None:
        try:
            srv.stop_hotkey()
            srv.set_window_hooks(None, None)
        except Exception:                       # noqa: BLE001
            pass
    try:
        mgr.shutdown(timeout)
    except Exception:                           # noqa: BLE001
        _log("关闭录制进程失败", traceback.format_exc())
    try:
        httpd.shutdown()                        # 停 serve_forever 循环
        httpd.server_close()                    # 真正释放监听端口
    except Exception:                           # noqa: BLE001
        _log("关闭本地服务失败", traceback.format_exc())


# -- 主流程 --------------------------------------------------------------

def run(port: int) -> int:
    """起服务 + 开原生窗口。返回进程退出码；NEEDS_BROWSER 表示应回退浏览器方式。"""
    _hide_console()

    try:
        import webview
    except Exception:                           # noqa: BLE001
        _fail("桌面窗口不可用：缺少 pywebview 依赖",
              traceback.format_exc(),
              BROWSER_HINT + "\n\n  装依赖  python -m pip install pywebview")
        return NEEDS_BROWSER

    ver = webview2_version()
    if not ver:
        _fail("桌面窗口不可用：未检测到 WebView2 运行时（Edge 内核）",
              hint=BROWSER_HINT + "\n\n  安装后即可用桌面窗口（免费，Win11 一般已预装）：\n"
                                 "  https://developer.microsoft.com/microsoft-edge/webview2/")
        return NEEDS_BROWSER
    print(f"WebView2 运行时: {ver}", flush=True)

    try:
        httpd, mgr, web_dir, srv = start_server(port)
    except Exception:                           # noqa: BLE001
        _fail("本地服务没起来（端口被占用或权限不足）", traceback.format_exc())
        return 1

    url = f"http://127.0.0.1:{port}/"
    print(f"界面地址: {url}\n关闭窗口即退出（会一并结束录制进程）", flush=True)
    icon = web_dir / "icon.ico"                 # 打包后静态资源在 _internal/app/web
    created = False
    rc = 0
    try:
        w, h, min_size = _window_size()
        win = webview.create_window("screen-studio", url=url, width=w, height=h,
                                    min_size=min_size, background_color="#14161c",
                                    text_select=True, zoomable=False)

        def _bring_front() -> None:
            win.restore()
            if sys.platform == "win32":
                try:
                    import ctypes
                    hwnd = ctypes.windll.user32.FindWindowW(None, "screen-studio")
                    if hwnd:
                        ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        ctypes.windll.user32.SetForegroundWindow(hwnd)
                except Exception:               # noqa: BLE001
                    pass

        srv.set_window_hooks(minimize=win.minimize, restore=_bring_front)
        hk = srv.start_hotkey()
        if hk:
            print(f"全局录制快捷键: {hk}", flush=True)
        created = True
        webview.start(icon=str(icon) if icon.is_file() else None)
    except KeyboardInterrupt:
        pass
    except Exception:                           # noqa: BLE001
        detail = traceback.format_exc()
        layer_broken = any(k in detail for k in _LAYER_FAILURES)
        if created and not layer_broken:
            # 窗口已经出来了，再开浏览器只会让用户更懵：报原因，退出码非零
            _fail("窗口异常退出", detail)
            rc = 1
        else:
            _fail("原生窗口启动失败", detail,
                  BROWSER_HINT + "\n\n  装依赖  python -m pip install -U pywebview")
            rc = NEEDS_BROWSER
    finally:
        stop_server(httpd, mgr, srv)
    return rc


if __name__ == "__main__":
    # 单独调试桌面外壳：python app/desktop.py [端口]
    # 正常入口是 launcher（它负责端口、--browser 兜底和 --run 分发）。
    import launcher
    raise SystemExit(run(launcher.free_port(int(sys.argv[1]) if len(sys.argv) > 1 else 8765)))
