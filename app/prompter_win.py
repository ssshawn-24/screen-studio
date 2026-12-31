#!/usr/bin/env python3
"""prompter_win —— 提词器窗口的独立进程。

为什么单独起一个进程：Tk 的 mainloop 必须在创建窗口的线程里跑，而在后台线程
里跑 Tk 会在解释器退出时抛 `Tcl_AsyncDelete: async handler deleted by the
wrong thread` 并直接把进程打崩（实测）。把它隔离成子进程后：
  - Tk 运行在自己的主线程，零线程问题
  - 提词器崩了也不影响录制/服务
  - 停止就是 terminate，不需要跨线程协调

参数从 stdin 读一段 JSON，启动结果从 stdout 回一行 JSON 给父进程。
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
import tkinter as tk

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GA_ROOT = 2

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
_user32.SetWindowDisplayAffinity.restype = ctypes.c_int
_user32.GetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
_user32.GetWindowDisplayAffinity.restype = ctypes.c_int
_user32.GetParent.argtypes = [ctypes.c_void_p]
_user32.GetParent.restype = ctypes.c_void_p
_user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
_user32.GetAncestor.restype = ctypes.c_void_p


def exclude_from_capture(win: tk.Misc) -> tuple[bool, str]:
    """标记为不可被屏幕捕获。

    三个必须做对的点（错一个就静默失效）：
    1. 用**顶层** hwnd：GetAncestor(winfo_id, GA_ROOT) 或 GetParent(winfo_id)。
       winfo_id() 本身是 Tk 的子窗口，对它设置会返回 0 且毫无效果。
    2. 调用前 update()，让顶层 hwnd 真正建立。
    3. 用 GetWindowDisplayAffinity 读回确认，不能只看 Set 的返回值。
    """
    try:
        win.update()
        wid = win.winfo_id()
        hwnd = _user32.GetAncestor(wid, GA_ROOT) or _user32.GetParent(wid)
        if not hwnd:
            return False, "no top-level hwnd"
        if not _user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
            return False, f"set failed err={ctypes.get_last_error()}"
        got = ctypes.c_uint(0)
        _user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(got))
        if got.value != WDA_EXCLUDEFROMCAPTURE:
            return False, f"readback=0x{got.value:X}"
        return True, f"hwnd=0x{hwnd:X}"
    except Exception as e:                                   # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        payload = {}

    text = str(payload.get("text") or "").strip()
    speed = float(payload.get("speed") or 1.0)
    font_size = int(payload.get("fontSize") or 34)
    alpha = float(payload.get("alpha") or 0.88)
    height_pct = float(payload.get("heightPct") or 0.24)
    at_bottom = bool(payload.get("atBottom"))
    pause_file = payload.get("pauseFile") or ""
    if not text:
        print(json.dumps({"excluded": False, "note": "empty text"}), flush=True)
        return 2

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", max(0.3, min(1.0, alpha)))
    except tk.TclError:
        pass

    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    h = max(90, int(sh * max(0.08, min(0.6, height_pct))))
    root.geometry(f"{sw}x{h}+0+{(sh - h - 6) if at_bottom else 6}")
    root.configure(bg="#0e0f13")

    tk.Frame(root, bg="#4c8dff", height=3).pack(fill=tk.X, side=tk.TOP)
    canvas = tk.Canvas(root, bg="#0e0f13", highlightthickness=0, bd=0)
    canvas.pack(fill=tk.BOTH, expand=True)

    fs = max(12, int(font_size * min(2.0, max(0.7, sh / 1080.0))))
    item = canvas.create_text(sw // 2, h, text=text, fill="#f2f4f8",
                              width=sw - 140, font=("Microsoft YaHei", fs),
                              anchor="n", justify="center")
    bb = canvas.bbox(item)
    total = (bb[3] - bb[1]) if bb else h
    if bb:
        canvas.move(item, 0, -(bb[1] - h))

    ok, note = exclude_from_capture(root)
    print(json.dumps({"excluded": ok, "note": note}), flush=True)

    state = {"y": float(h), "last": None, "drag": None}

    def paused() -> bool:
        if not pause_file:
            return False
        try:
            return os.path.exists(pause_file)
        except Exception:                                    # noqa: BLE001
            return False

    def tick() -> None:
        now = time.perf_counter()
        dt = 0.016 if state["last"] is None else min(0.1, now - state["last"])
        state["last"] = now
        if not paused():
            state["y"] -= dt * 66.0 * max(0.1, speed)
            canvas.coords(item, sw // 2, state["y"])
            if state["y"] < -(total + 60):
                state["y"] = float(h)
                canvas.coords(item, sw // 2, state["y"])
        root.after(16, tick)

    def on_press(e) -> None:
        state["drag"] = (e.x_root, e.y_root, root.winfo_x(), root.winfo_y())

    def on_drag(e) -> None:
        d = state["drag"]
        if d:
            root.geometry(f"+{d[2] + (e.x_root - d[0])}+{d[3] + (e.y_root - d[1])}")

    root.bind("<ButtonPress-1>", on_press)
    root.bind("<B1-Motion>", on_drag)
    root.bind("<Escape>", lambda e: root.quit())
    root.after(16, tick)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
