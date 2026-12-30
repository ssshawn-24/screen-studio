#!/usr/bin/env python3
"""launcher —— 双击入口：起本地服务并打开界面。

用法：
    python app/launcher.py            # 桌面窗口（pywebview + WebView2）
    python app/launcher.py 9000       # 指定端口
    python app/launcher.py --browser  # 浏览器兜底（不依赖任何第三方包）
    python app/launcher.py --serve    # 只起服务，不开界面（排查/自检用）
    screen-studio.exe --run tools/xxx.py args...   # 打包后：当一个解释器用

为什么要 `--run`：打包成 exe 之后 `sys.executable` 是 exe 自己，不能拿它去跑
`tools/render.py`。所以同一个 exe 兼作解释器：`--run <脚本>` 就用 runpy 把那个
脚本当 `__main__` 执行（脚本目录要自己塞进 sys.path，run_path 不代劳）。

为什么默认是桌面窗口、浏览器只是兜底：前者双击就进、有任务栏图标、没有地址栏；
但 WebView2 运行时不是每台机器都装齐，所以 `--browser` 那条路必须一直能走，
launcher 在窗口层不可用时会自动退过去（见 app/desktop.py 的 NEEDS_BROWSER）。
两条路跑的是同一个 server.py + app/web/index.html，不存在功能差异。
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _bundle_bin() -> None:
    """打包版把 ffmpeg/ffprobe 放在 exe 旁边的 bin/，塞进 PATH 让所有子进程都能用。"""
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else HERE.parent
    b = base / "bin"
    if b.is_dir():
        os.environ["PATH"] = str(b) + os.pathsep + os.environ.get("PATH", "")


def _ensure_stdio() -> None:
    """--windowed 打包版双击启动时没有控制台，sys.stdout/stderr 可能是 None；
    补成 devnull 防止 print() 报 AttributeError。子进程（--run）挂了管道时句柄有效，不受影响。
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _run_script(script: str, args: list[str]) -> int:
    import runpy
    _ensure_stdio()
    p = Path(script).resolve()
    if not p.is_file():
        print(f"找不到脚本: {p}", file=sys.stderr)
        return 2
    # stdout/stderr 被 jobs.py 用管道读：块缓冲会让日志憋到进程退出才出现；
    # 冻结后的 stdio 也不认 PYTHONIOENCODING（实测恒为 gbk），父进程按 UTF-8
    # 解码就成乱码，所以管道场景统一改成 UTF-8 行缓冲。控制台直跑保持原样。
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(line_buffering=True, encoding="utf-8",
                                   errors="replace")
        except Exception:
            pass
    sys.path.insert(0, str(p.parent))
    sys.argv = [str(p)] + list(args)
    try:
        runpy.run_path(str(p), run_name="__main__")
    except SystemExit as e:
        return int(e.code or 0)
    return 0


_ensure_stdio()
_bundle_bin()
if getattr(sys, "frozen", False) and len(sys.argv) > 2 and sys.argv[1] == "--run":
    raise SystemExit(_run_script(sys.argv[2], sys.argv[3:]))

sys.path.insert(0, str(HERE))

from server import serve, start_hotkey, stop_hotkey  # noqa: E402


def free_port(preferred: int) -> int:
    for p in [preferred] + list(range(preferred + 1, preferred + 20)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # 不能设 SO_REUSEADDR：Windows 上它允许两个 socket 绑同一个端口，
            # 于是"探测是否有空位"永远返回成功，第二份实例会跟第一份抢同一个
            # 端口的请求——录制就记到别人家的服务里去了。裸 bind 才判得准。
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise SystemExit(f"{preferred}~{preferred+19} 全部被占用，换一个端口再试")


def serve_only(port: int) -> int:
    """只起服务不开界面：打包自检、远程调试、给别的机器探活都用它。"""
    httpd = serve("127.0.0.1", port)
    print(f"http://127.0.0.1:{port}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def browser_main(port: int) -> int:
    httpd = serve("127.0.0.1", port)
    hk = start_hotkey()
    url = f"http://127.0.0.1:{port}/"

    print("=" * 56)
    print("  screen-studio （浏览器模式）")
    print(f"  界面地址: {url}")
    if hk:
        print(f"  全局快捷键: {hk}")
    print("  关闭本窗口即停止服务")
    print("=" * 56)

    def open_browser() -> None:
        time.sleep(0.6)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=open_browser, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        stop_hotkey()
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    flags = {a.lower() for a in args if a.startswith("--")}
    rest = [a for a in args if not a.startswith("--")]
    port = int(rest[0]) if rest else 8765
    port = free_port(port)

    if "--serve" in flags:
        return serve_only(port)
    if "--browser" not in flags:
        import desktop
        rc = desktop.run(port)
        if rc != desktop.NEEDS_BROWSER:
            return rc
        print("\n[launcher] 桌面窗口不可用，自动回退浏览器方式 …", flush=True)
    return browser_main(port)


if __name__ == "__main__":
    raise SystemExit(main())
