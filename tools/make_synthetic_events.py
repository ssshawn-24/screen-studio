#!/usr/bin/env python3
"""合成 golden 轨迹 —— 为 autozoom 生成确定的输入样本。

为什么需要：本会话禁止输入注入（SetCursorPos 返回 0，光标被钉死在固定点），
真机采集只能验证"125Hz 采样率 + 二进制格式"，无法产出有形状的轨迹。
于是把真实录制到的 video + frames.idx 复用，只替换 events.bin 为脚本化场景，
构成 golden fixture：P2 的 autozoom 将以此做快照测试。

场景覆盖 autozoom 必须区分的全部模式：
    长停顿 / 快速跳转 / 点击锚点 / 中速移动 / 阅读型微动 / 缓慢漂移

用法:
    python tools/make_synthetic_events.py \
        --src fixtures/p0-demo.ssproj --out fixtures/p0-synthetic.ssproj
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import sys
import time

EV_MAGIC = 0x53535201
EV_HEADER = struct.Struct("<IHHqiiII")
EV_REC = struct.Struct("<qb3xiiii4x")
KIND_CURSOR, KIND_BUTTON = 1, 2
FLAG_VISIBLE = 1
HZ = 125
CURSOR_HANDLE = 0x00010003  # 任意非零值，渲染期按需映射样式


def smoothstep(k: float) -> float:
    k = max(0.0, min(1.0, k))
    return k * k * (3.0 - 2.0 * k)


# 场景：(起始秒, 结束秒, 类型, 参数)
# 屏幕 1920x1080
SCENE = [
    (0.0, 1.5, "still", (400, 300)),
    (1.5, 2.5, "move", (400, 300, 1200, 600)),      # 快速跳转 ~1250 px/s
    (2.5, 3.0, "still", (1200, 600)),                # 点击前的停顿
    (3.0, 3.1, "click", (1200, 600, 1)),             # 左键点击
    (3.1, 4.1, "move", (1200, 600, 800, 820)),       # 中速移动
    (4.1, 4.6, "still", (800, 820)),
    (4.6, 5.5, "move", (800, 820, 1500, 200)),       # 长距离快速移动
    (5.5, 6.0, "still", (1500, 200)),
    (6.0, 6.1, "click", (1500, 200, 1)),
    # 段间位置必须首尾相接，否则会造出不真实的瞬移速度尖峰
    (6.1, 6.8, "move", (1500, 200, 900, 500)),
    (6.8, 8.6, "micro", (900, 500, 18, 1.7)),        # 阅读型微动
    (8.6, 9.2, "still", (900, 500)),
    (9.2, 10.2, "move", (900, 500, 600, 900)),       # 缓慢漂移
    (10.2, 12.0, "still", (600, 900)),
]


def pos_at(t: float):
    """返回 (x, y, is_click_down_at)；按场景求位置。"""
    for t0, t1, kind, p in SCENE:
        if t0 <= t < t1:
            k = (t - t0) / max(t1 - t0, 1e-9)
            if kind == "still":
                return p[0], p[1], None
            if kind == "move":
                x0, y0, x1, y1 = p
                s = smoothstep(k)
                return x0 + (x1 - x0) * s, y0 + (y1 - y0) * s, None
            if kind == "micro":
                cx, cy, amp, freq = p
                return (cx + amp * __import__("math").sin(t * freq * 6.283),
                        cy + amp * 0.6 * __import__("math").cos(t * freq * 5.1), None)
            if kind == "click":
                # 点击在段首 60ms 内产生 down → up
                phase = "down" if k < 0.5 else "up"
                return p[0], p[1], (p[2], phase)
    return SCENE[-1][3][0], SCENE[-1][3][1], None


def generate(duration: float, start_us: int, screen) -> tuple[bytes, int, int]:
    records: list[bytes] = []
    clicks = 0
    n = int(duration * HZ)
    down_state: dict[int, bool] = {}
    for i in range(n):
        t = i / HZ
        x, y, click = pos_at(t)
        t_us = start_us + int(t * 1e6)
        records.append(
            EV_REC.pack(t_us, KIND_CURSOR, int(x), int(y), CURSOR_HANDLE, FLAG_VISIBLE)
        )
        if click:
            btn, phase = click
            want = phase == "down"
            if down_state.get(btn) != want:
                down_state[btn] = want
                records.append(
                    EV_REC.pack(t_us, KIND_BUTTON, btn, 1 if want else 0, int(x), int(y))
                )
                if want:
                    clicks += 1
    header = EV_HEADER.pack(
        EV_MAGIC, 1, 0, start_us, screen[0], screen[1], screen[2], screen[3]
    )
    return header + b"".join(records), len(records), clicks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--duration", type=float, default=12.0)
    a = ap.parse_args()

    with open(os.path.join(a.src, "project.json"), encoding="utf-8") as f:
        src = json.load(f)
    rec = src["recordings"][0]
    rid = rec["id"]

    src_media = os.path.join(a.src, "media", rid)
    out_media = os.path.join(a.out, "media", rid)
    os.makedirs(out_media, exist_ok=True)
    for name in ("video.mkv", "frames.idx"):
        shutil.copy2(os.path.join(src_media, name), os.path.join(out_media, name))

    vs = rec["source"]["virtualScreen"]
    start_us = time.perf_counter_ns() // 1000
    blob, count, clicks = generate(a.duration, start_us, (vs["x"], vs["y"], vs["w"], vs["h"]))

    with open(os.path.join(out_media, "events.bin"), "wb") as f:
        f.write(blob)

    rec = dict(rec)
    rec["clock"] = "qpc"
    # golden fixture 的时间基准自洽：事件与视频都以 start_us 为原点
    rec["captureStartUs"] = start_us
    rec["videoT0Us"] = start_us
    rec["eventsT0Us"] = start_us
    rec["eventCount"] = count
    rec["synthetic"] = True
    rec["durationUs"] = int(a.duration * 1e6)
    src["recordings"][0] = rec
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "project.json"), "w", encoding="utf-8") as f:
        json.dump(src, f, ensure_ascii=False, indent=2)

    print(f"合成轨迹 → {os.path.abspath(a.out)}")
    print(f"  {count} 条事件 / {a.duration:g}s ({HZ}Hz), 点击 {clicks} 次")
    print(f"  events.bin {len(blob)} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
