#!/usr/bin/env python3
"""光标轨迹探针 —— 在录制期间生成一段可控的鼠标轨迹，用于验证事件采集质量。

轨迹：李萨如曲线（高速度段 + 转折），中间插入若干 300ms 停顿，
末尾静止 —— 正好覆盖 autozoom 需要区分的三种状态：
    快速移动 / 停顿（dwell）/ 点击锚点。

仅用于本机 P0 验证，不进入产品代码。
用法: python tools/move_cursor_probe.py [秒数]
"""

import ctypes
import math
import sys
import time

user32 = ctypes.WinDLL("user32")
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]

SM_CXSCREEN, SM_CYSCREEN = 0, 1


def main() -> int:
    total = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    active = max(total - 3.0, 0.5)  # 末尾 3 秒静止
    w = user32.GetSystemMetrics(SM_CXSCREEN)
    h = user32.GetSystemMetrics(SM_CYSCREEN)
    if w <= 0 or h <= 0:
        print("无法读取屏幕尺寸", file=sys.stderr)
        return 1

    t0 = time.perf_counter()
    last_pause = -1.0
    while True:
        t = time.perf_counter() - t0
        if t >= active:
            break
        x = int(w * 0.5 + w * 0.30 * math.sin(t * 1.7))
        y = int(h * 0.5 + h * 0.25 * math.sin(t * 2.3 + 1.0))
        user32.SetCursorPos(max(0, min(w - 1, x)), max(0, min(h - 1, y)))
        # 每 ~2.5s 插一个 300ms 停顿，制造可被 autozoom 识别的 dwell
        if t - last_pause > 2.5:
            last_pause = t
            time.sleep(0.3)
        else:
            time.sleep(0.005)
    time.sleep(max(total - active, 0.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
