#!/usr/bin/env python3
"""launcher —— 双击入口：起本地服务并自动打开浏览器。

用法：
    python app/launcher.py            # 默认 127.0.0.1:8765
    python app/launcher.py 9000       # 指定端口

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
