#!/usr/bin/env python3
"""cursorfx —— 按事件轨迹重绘矢量光标。

为什么必须重绘而不是录制时烧进画面：
  1. 录制时 `draw_mouse=0`，画面里没有光标；zoom 2× 时系统光标会很糊
  2. 矢量重绘可以在任意缩放下保持锐利
  3. 才能做点击脉冲、轨迹平滑、按内容类型换光标样式

坐标系：事件是**源图物理像素**，渲染时按当前 viewport 变换到画布坐标，
所以光标天然跟随缩放，不需要额外处理。
"""

from __future__ import annotations

import math
import struct

from PIL import Image, ImageDraw

EV_MAGIC = 0x53535201
EV_HEADER = struct.Struct("<IHHqiiII")
EV_REC = struct.Struct("<qb3xiiii4x")
KIND_CURSOR, KIND_BUTTON = 1, 2
FLAG_VISIBLE = 1

# 经典箭头指针，归一化到 height=1.0，宽度约 0.72
SHAPE = [
    (0.06, 0.00), (0.06, 0.96), (0.29, 0.71), (0.44, 1.00),
    (0.59, 0.90), (0.45, 0.62), (0.72, 0.62),
]

_cache: dict[int, Image.Image] = {}


def read_events(path: str):
    raw = open(path, "rb").read()
    magic = struct.unpack_from("<I", raw, 0)[0]
    if magic != EV_MAGIC:
        raise ValueError("bad events magic")
    n = (len(raw) - EV_HEADER.size) // EV_REC.size
    out = []
    off = EV_HEADER.size
    for _ in range(n):
        out.append(EV_REC.unpack_from(raw, off))
        off += EV_REC.size
    return out


def make_cursor(height: int) -> Image.Image:
    """4× 超采样后缩回来，得到抗锯齿边缘；结果按尺寸缓存。"""
    height = max(10, int(height))
    if height in _cache:
        return _cache[height]
    ss = 4
    w = max(6, int(round(height * 0.72)))
    big = Image.new("RGBA", (w * ss, height * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    pts = [(x * w * ss, y * height * ss) for (x, y) in SHAPE]
    d.polygon(pts, fill=(20, 20, 22, 255),
              outline=(255, 255, 255, 255), width=max(1, int(1.6 * ss)))
    img = big.resize((w, height), Image.LANCZOS)
    # 落一层很淡的投影，避免在浅色内容上糊掉
    shadow = Image.new("RGBA", (w + 4, height + 4), (0, 0, 0, 0))
    a = img.split()[3].point(lambda v: int(v * 0.35))
    sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sh.putalpha(a)
    shadow.paste(sh, (3, 3), sh)
    shadow.alpha_composite(img, (0, 0))
    _cache[height] = shadow
    return shadow


def sample_at(samples, t: float):
    """二分查找 + 线性插值，返回 (x, y, visible) 或 None。"""
    if not samples:
        return None
    lo, hi = 0, len(samples)
    while lo < hi:
        mid = (lo + hi) // 2
        if samples[mid][0] < t:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        s = samples[0]
        return (s[1], s[2], s[3])
    if lo >= len(samples):
        s = samples[-1]
        return (s[1], s[2], s[3])
    a, b = samples[lo - 1], samples[lo]
    span = b[0] - a[0]
    k = 0.0 if span <= 0 else max(0.0, min(1.0, (t - a[0]) / span))
    return (a[1] + (b[1] - a[1]) * k, a[2] + (b[2] - a[2]) * k, a[3])


def load_track(events_path: str, vt0: int, duration: float, fps: int,
               vs, src_w: int, src_h: int):
    """返回 (每帧光标 [(x,y,visible)|None], 点击 [(t,x,y)])，坐标已减去虚拟屏偏移。"""
    samples, clicks = [], []
    for (t, kind, a, b, c, d) in read_events(events_path):
        tv = (t - vt0) / 1e6
        if tv < -0.5 or tv > duration + 0.5:
            continue
        if kind == KIND_CURSOR:
            samples.append((tv, a - vs[0], b - vs[1], bool(d & FLAG_VISIBLE)))
        elif kind == KIND_BUTTON and b == 1:
            clicks.append((tv, c - vs[0], d - vs[1]))
    samples.sort(key=lambda s: s[0])

    n = int(duration * fps)
    track = [sample_at(samples, i / fps) for i in range(n)]
    return track, clicks


def smooth_track(track: list, fps: int = 60, tau: float = 0.028) -> list:
    """零相位双向平滑：消除手部微抖，同时不引入相位滞后（点击时刻仍精准落点）。

    只在同一段连续可见且无瞬移跳变（≤320px/帧）的区间内平滑，保留起止点不漂移。
    """
    n = len(track)
    if n < 3 or tau <= 0:
        return list(track)
    dt = 1.0 / max(1, fps)
    alpha = 1.0 - math.exp(-dt / tau)
    out = list(track)

    def _smooth_span(i0: int, i1: int) -> None:
        if i1 - i0 < 3:
            return
        xs = [track[k][0] for k in range(i0, i1)]
        ys = [track[k][1] for k in range(i0, i1)]
        # 前向 + 后向双向 EMA = 零相位滤波，平滑且不滞后
        fx, fy = xs[:], ys[:]
        for k in range(1, len(xs)):
            fx[k] = fx[k - 1] + (xs[k] - fx[k - 1]) * alpha
            fy[k] = fy[k - 1] + (ys[k] - fy[k - 1]) * alpha
        bx, by = fx[:], fy[:]
        for k in range(len(xs) - 2, -1, -1):
            bx[k] = bx[k + 1] + (fx[k] - bx[k + 1]) * alpha
            by[k] = by[k + 1] + (fy[k] - by[k + 1]) * alpha
        # 端帧锚定原值，防止边缘偏移
        bx[0], by[0] = xs[0], ys[0]
        bx[-1], by[-1] = xs[-1], ys[-1]
        for idx, k in enumerate(range(i0, i1)):
            out[k] = (bx[idx], by[idx], track[k][2])

    start = None
    for i in range(n):
        c = track[i]
        vis = bool(c and c[2])
        if not vis:
            if start is not None:
                _smooth_span(start, i)
                start = None
            continue
        if start is None:
            start = i
        else:
            prev = track[i - 1]
            if math.hypot(c[0] - prev[0], c[1] - prev[1]) > 320.0:
                _smooth_span(start, i)
                start = i
    if start is not None:
        _smooth_span(start, n)
    return out


def click_pulse(clicks, t: float, life: float = 0.32):
    """返回点击位置与 0..1 的脉冲进度（点击后 life 秒内有效）。"""
    live = []
    for (ct, x, y) in clicks:
        age = t - ct
        if 0.0 <= age <= life:
            live.append((x, y, age / life))
    return live
