#!/usr/bin/env python3
"""launcher —— 双击入口：起本地服务并自动打开浏览器。

用法：
    python app/launcher.py            # 默认 127.0.0.1:8765
    python app/launcher.py 9000       # 指定端口
    screen-studio.exe --run tools/xxx.py args...   # 打包后：当一个解释器用

为什么要 `--run`：打包成 exe 之后 `sys.executable` 是 exe 自己，不能拿它去跑
`tools/render.py`。所以同一个 exe 兼作解释器：`--run <脚本>` 就用 runpy 把那个
脚本当 `__main__` 执行（脚本目录要自己塞进 sys.path，run_path 不代劳）。

为什么是「本地服务 + 浏览器」而不是原生窗口：这台机器 pip 装不了 PySide6/PyQt
（PyPI 可达但 pip 卡在沙箱文件操作上），而 tkinter 又没有能流畅播放视频的控件。
浏览器原生 <video> 是唯一能 60fps 预览且零依赖的方案。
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


def _run_script(script: str, args: list[str]) -> int:
    import runpy
    p = Path(script).resolve()
    if not p.is_file():
        print(f"找不到脚本: {p}", file=sys.stderr)
        return 2
    # stdout/stderr 被 jobs.py 用管道读：块缓冲会让日志憋到进程退出才出现；
    # 冻结后的 stdio 也不认 PYTHONIOENCODING（实测恒为 gbk），父进程按 UTF-8
    # 解码就成乱码，所以管道场景统一改成 UTF-8 行缓冲。控制台直跑保持原样。
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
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


_bundle_bin()
if getattr(sys, "frozen", False) and len(sys.argv) > 2 and sys.argv[1] == "--run":
    raise SystemExit(_run_script(sys.argv[2], sys.argv[3:]))

sys.path.insert(0, str(HERE))

from server import serve  # noqa: E402


def free_port(preferred: int) -> int:
    for p in [preferred] + list(range(preferred + 1, preferred + 20)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise SystemExit(f"{preferred}~{preferred+19} 全部被占用，换一个端口再试")


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    port = free_port(port)
    httpd = serve("127.0.0.1", port)
    url = f"http://127.0.0.1:{port}/"

    print("=" * 56)
    print("  screen-studio")
    print(f"  界面地址: {url}")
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
