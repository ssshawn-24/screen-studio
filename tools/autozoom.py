#!/usr/bin/env python3
"""autozoom —— 从光标事件流生成平滑的 viewport 轨迹。

这是 Screen Studio 类产品的差异化核心：让人工智能"猜"出观众此刻该看哪里，
并且把这个猜测做成**不像机器**的运动。

流水线（与 README §7 一致）：
    1. 兴趣点提取   速度 / 停顿(dwell) / 点击(click)
    2. 段生成       时间聚类 -> bbox + 加权重心 -> scale
    3. 抖动抑制     迟滞 + 最短段时长 + 相邻段合并
    4. 临界阻尼弹簧 240Hz 积分，零过冲，再采样到输出帧率
    5. 边界钳制     保证 viewport 不越出源图（否则露黑边）

输出 zoom.json，供渲染器逐帧查表。

用法:
    python tools/autozoom.py fixtures/p0-synthetic.ssproj
    python tools/autozoom.py fixtures/p0-synthetic.ssproj --selftest
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import struct
import sys

EV_MAGIC = 0x53535201
EV_HEADER = struct.Struct("<IHHqiiII")
EV_REC = struct.Struct("<qb3xiiii4x")
KIND_CURSOR, KIND_BUTTON, KIND_GAP = 1, 2, 3

# --- 可调参数（产品化时这些要进设置面板）---------------------------------
DWELL_SPEED = 40.0        # px/s 以下算停顿
DWELL_MIN_MS = 250        # 停顿至少这么长才算兴趣点
CLICK_WEIGHT = 3.0        # 点击的权重（相对停顿）
CLUSTER_GAP_MS = 400      # 兴趣点间隔小于此值则并成一段
FOCUS_PAD = 1.8           # bbox 外扩倍数，留呼吸空间
MIN_FOCUS_W = 640         # 兴趣框最小宽度：1920/640=3，配合 MAX_ZOOM 落到 2.0
MAX_ZOOM = 2.0
MIN_ZOOM = 1.0
ZOOM_ENTER = 1.25         # 迟滞：超过此值才进入缩放
ZOOM_EXIT = 1.10          # 迟滞：低于此值才退出
MIN_SEG_MS = 800          # 最短缩放段
MERGE_GAP_MS = 1000       # 相邻段间隔小于此值合并（太短会来回呼吸，很晃）
SPRING_K = 120.0          # 临界阻尼弹簧刚度
SIM_HZ = 240              # 积分频率
MEDIAN_WIN = 5            # 速度中值滤波窗口，去瞬移尖峰


# --------------------------------------------------------------------------


def read_index(path: str):
    raw = open(path, "rb").read()
    magic = struct.unpack_from("<I", raw, 0)[0]
    if magic != 0x46584E44:
        raise ValueError("bad idx magic")
    count = struct.unpack_from("<q", raw, 8)[0]
    out = []
    off = 16
    for _ in range(count):
        pts, dur, key, _pad = struct.unpack_from("<qqII", raw, off)
        out.append((pts, dur, bool(key)))
        off += 24
    return out


def read_events(path: str):
    raw = open(path, "rb").read()
    magic, ver, flags, t0, sx, sy, sw, sh = EV_HEADER.unpack_from(raw, 0)
    if magic != EV_MAGIC:
        raise ValueError("bad events magic")
    n = (len(raw) - EV_HEADER.size) // EV_REC.size
    evs = []
    off = EV_HEADER.size
    for _ in range(n):
        t, kind, a, b, c, d = EV_REC.unpack_from(raw, off)
        evs.append((t, kind, a, b, c, d))
        off += EV_REC.size
    return evs


def median_filter(xs, win: int):
    if win <= 1 or len(xs) < win:
        return list(xs)
    h = win // 2
    out = []
    for i in range(len(xs)):
        lo = max(0, i - h)
        hi = min(len(xs), i + h + 1)
        out.append(statistics.median(xs[lo:hi]))
    return out


# --------------------------------------------------------------------------
# 1. 兴趣点
# --------------------------------------------------------------------------


def extract_interest(cursor, clicks):
    """cursor: [(t_s, x, y)]  按时间升序；clicks: [(t_s, x, y)]"""
    if len(cursor) < 3:
        return []

    speeds = [0.0]
    for i in range(1, len(cursor)):
        dt = cursor[i][0] - cursor[i - 1][0]
        if dt <= 0:
            speeds.append(0.0)
            continue
        dx = cursor[i][1] - cursor[i - 1][1]
        dy = cursor[i][2] - cursor[i - 1][2]
        speeds.append(math.hypot(dx, dy) / dt)
    speeds = median_filter(speeds, MEDIAN_WIN)

    points = []  # (t_s, x, y, weight)

    # 停顿段：v < DWELL_SPEED 连续超过 DWELL_MIN_MS
    run_start = None
    for i, (t, x, y) in enumerate(cursor):
        slow = speeds[i] < DWELL_SPEED
        if slow and run_start is None:
            run_start = i
        if not slow and run_start is not None:
            span = (t - cursor[run_start][0]) * 1000.0
            if span >= DWELL_MIN_MS:
                # 整段取平均位置，而不是逐点，避免把停顿拆成几十个点
                seg = cursor[run_start:i]
                mx = sum(p[1] for p in seg) / len(seg)
                my = sum(p[2] for p in seg) / len(seg)
                points.append(((t + cursor[run_start][0]) / 2, mx, my, 1.0))
            run_start = None
    if run_start is not None:
        t = cursor[-1][0]
        span = (t - cursor[run_start][0]) * 1000.0
        if span >= DWELL_MIN_MS:
            seg = cursor[run_start:]
            mx = sum(p[1] for p in seg) / len(seg)
            my = sum(p[2] for p in seg) / len(seg)
            points.append(((t + cursor[run_start][0]) / 2, mx, my, 1.0))

    # 点击：权重最高
    for (t, x, y) in clicks:
        points.append((t, x, y, CLICK_WEIGHT))

    points.sort(key=lambda p: p[0])
    return points


# --------------------------------------------------------------------------
# 2+3. 段生成与抖动抑制
# --------------------------------------------------------------------------


def build_segments(points, out_w, out_h, duration):
    if not points:
        return []

    # 时间聚类
    clusters = []
    cur = [points[0]]
    for p in points[1:]:
        if (p[0] - cur[-1][0]) * 1000.0 <= CLUSTER_GAP_MS:
            cur.append(p)
        else:
            clusters.append(cur)
            cur = [p]
    clusters.append(cur)

    segs = []
    for cl in clusters:
        wsum = sum(p[3] for p in cl)
        cx = sum(p[1] * p[3] for p in cl) / wsum
        cy = sum(p[2] * p[3] for p in cl) / wsum
        xs = [p[1] for p in cl]
        ys = [p[2] for p in cl]
        # 兴趣框至少 MIN_FOCUS_W，且外扩 FOCUS_PAD
        bw = max((max(xs) - min(xs)) * FOCUS_PAD, MIN_FOCUS_W)
        bh = max((max(ys) - min(ys)) * FOCUS_PAD, MIN_FOCUS_W * out_h / out_w)
        # 用屏幕比例约束：框不能比整屏还大
        scale_w = out_w / bw
        scale_h = out_h / bh
        scale = min(scale_w, scale_h, MAX_ZOOM)
        scale = max(scale, MIN_ZOOM)

        # 段中心必须让 viewport 留在源图内：否则弹簧从第一帧起就朝画面外加速，
        # 前几百毫秒的轨迹全是钳制后的贴边状态。编辑器拖拽也走同一套钳制。
        half_w = out_w / (2.0 * scale)
        half_h = out_h / (2.0 * scale)
        cx = min(max(cx, half_w), out_w - half_w)
        cy = min(max(cy, half_h), out_h - half_h)

        t0 = cl[0][0] - 0.25
        t1 = cl[-1][0] + 0.45
        segs.append({
            "t0": max(0.0, t0),
            "t1": min(duration, t1),
            "cx": cx, "cy": cy, "scale": scale,
            "hits": len(cl),
        })

    # 合并重叠 / 过近
    merged = []
    for s in segs:
        if merged and (s["t0"] - merged[-1]["t1"]) * 1000.0 < MERGE_GAP_MS:
            m = merged[-1]
            span = max(m["t1"], s["t1"]) - m["t0"]
            if span > 0:
                w1 = max(m["t1"] - m["t0"], 1e-6)
                w2 = max(s["t1"] - s["t0"], 1e-6)
                m["cx"] = (m["cx"] * w1 + s["cx"] * w2) / (w1 + w2)
                m["cy"] = (m["cy"] * w1 + s["cy"] * w2) / (w1 + w2)
                m["scale"] = max(m["scale"], s["scale"])
            m["t1"] = max(m["t1"], s["t1"])
            m["hits"] += s["hits"]
        else:
            merged.append(dict(s))

    # 迟滞 + 最短段
    out = []
    for s in merged:
        if s["scale"] < ZOOM_ENTER:
            continue                                  # 达不到进入阈值，不缩放
        if (s["t1"] - s["t0"]) * 1000.0 < MIN_SEG_MS:
            # 太短：延长到最短，而不是直接丢（丢会漏掉点击）
            mid = (s["t0"] + s["t1"]) / 2
            half = MIN_SEG_MS / 2000.0
            s["t0"] = max(0.0, mid - half)
            s["t1"] = min(duration, mid + half)
        out.append(s)
    return out


# --------------------------------------------------------------------------
# 4. 弹簧平滑
# --------------------------------------------------------------------------


def spring_track(segments, duration, out_w, out_h):
    """在 SIM_HZ 上积分，返回 240Hz 的 [(cx, cy, scale)]。"""
    n = int(duration * SIM_HZ) + 1
    if n <= 0:
        return []
    c = 2.0 * math.sqrt(SPRING_K)
    dt = 1.0 / SIM_HZ

    # 目标视口：段内指向段中心，段外回到全画面
    targets = [(out_w / 2.0, out_h / 2.0, 1.0)] * n
    for s in segments:
        i0 = max(0, int(s["t0"] * SIM_HZ))
        i1 = min(n, int(s["t1"] * SIM_HZ) + 1)
        for i in range(i0, i1):
            targets[i] = (s["cx"], s["cy"], s["scale"])

    x = list(targets[0])
    v = [0.0, 0.0, 0.0]
    track = []
    for tg in targets:
        for k in range(3):
            a = SPRING_K * (tg[k] - x[k]) - c * v[k]
            v[k] += a * dt
            x[k] += v[k] * dt
        # 5. 边界钳制：viewport 不得越出源图
        w = out_w / max(x[2], 1e-6)
        h = out_h / max(x[2], 1e-6)
        cx = min(max(x[0], w / 2.0), out_w - w / 2.0)
        cy = min(max(x[1], h / 2.0), out_h - h / 2.0)
        track.append((cx, cy, max(x[2], 1e-6)))
    return track


def sample_track(track, duration, fps):
    frames = []
    n = int(duration * fps)
    for i in range(n):
        t = i / fps
        idx = min(len(track) - 1, max(0, int(round(t * SIM_HZ))))
        cx, cy, sc = track[idx]
        frames.append([round(t, 4), round(cx, 2), round(cy, 2), round(sc, 4)])
    return frames


# --------------------------------------------------------------------------


def analyze(proj_path: str, fps: int, verbose: bool = True):
    with open(os.path.join(proj_path, "project.json"), encoding="utf-8") as f:
        proj = json.load(f)
    rec = proj["recordings"][0]
    media = os.path.join(proj_path, "media", rec["id"])

    frames_idx = read_index(os.path.join(media, "frames.idx"))
    duration = (frames_idx[-1][0] + frames_idx[-1][1]) / 1e6 if frames_idx else 0.0
    evs = read_events(os.path.join(media, "events.bin"))

    vt0 = rec.get("videoT0Us") or rec.get("captureStartUs") or 0
    vs = rec["source"]["virtualScreen"]
    out_w, out_h = vs["w"], vs["h"]

    cursor, clicks = [], []
    for (t, kind, a, b, c, d) in evs:
        tv = (t - vt0) / 1e6
        if tv < 0 or tv > duration:
            continue
        if kind == KIND_CURSOR:
            cursor.append((tv, a - vs["x"], b - vs["y"]))
        elif kind == KIND_BUTTON and b == 1:  # down
            clicks.append((tv, c - vs["x"], d - vs["y"]))

    points = extract_interest(cursor, clicks)
    segs = build_segments(points, out_w, out_h, duration)
    track = spring_track(segs, duration, out_w, out_h)
    frames = sample_track(track, duration, fps)

    if verbose:
        print(f"录制时长 {duration:.2f}s，光标样本 {len(cursor)}，点击 {len(clicks)}")
        print(f"兴趣点 {len(points)} 个 → 缩放段 {len(segs)} 段")
        for s in segs:
            print(f"  {s['t0']:6.2f}s → {s['t1']:6.2f}s  "
                  f"scale {s['scale']:.2f}  center ({s['cx']:.0f},{s['cy']:.0f})  hits {s['hits']}")
        sc = [f[3] for f in frames]
        if sc:
            print(f"viewport: scale {min(sc):.2f} ~ {max(sc):.2f}，"
                  f"平均 {sum(sc)/len(sc):.2f}")

    return {
        "fps": fps, "durationUs": int(duration * 1e6),
        "width": out_w, "height": out_h,
        "segments": segs, "frames": frames,
    }


def selftest(proj_path: str) -> int:
    """synthetic fixture 的场景是已知的，逐条断言。"""
    fps = 60
    r = analyze(proj_path, fps, verbose=False)
    segs, frames = r["segments"], r["frames"]
    fails = []

    # 场景里只有 2 次点击、6 段停顿，段数不该爆炸
    if not (1 <= len(segs) <= 8):
        fails.append(f"段数 {len(segs)} 不合理（期望 1~8）")

    for s in segs:
        if not (MIN_ZOOM <= s["scale"] <= MAX_ZOOM + 1e-6):
            fails.append(f"scale {s['scale']} 越界")
        w = r["width"] / s["scale"]
        half = w / 2
        if s["cx"] - half < -1 or s["cx"] + half > r["width"] + 1:
            fails.append(f"段中心 {s['cx']} 导致 viewport 越界")

    # 边界钳制必须真的生效：所有帧的视口都必须落在源图内
    for (t, cx, cy, sc) in frames:
        w = r["width"] / sc
        h = r["height"] / sc
        if cx - w / 2 < -0.5 or cx + w / 2 > r["width"] + 0.5:
            fails.append(f"t={t} viewport 横向越界 cx={cx} w={w}")
            break
        if cy - h / 2 < -0.5 or cy + h / 2 > r["height"] + 0.5:
            fails.append(f"t={t} viewport 纵向越界 cy={cy} h={h}")
            break

    # 弹簧不得过冲：到达 target 后不应继续往外走
    peak = max((f[3] for f in frames), default=1.0)
    tgt = max((s["scale"] for s in segs), default=1.0)
    if peak > tgt + 0.02:
        fails.append(f"弹簧过冲：峰值 {peak:.3f} > 目标 {tgt:.3f}")

    if fails:
        print("selftest 失败:")
        for f in fails:
            print("  ✗", f)
        return 1
    print(f"selftest 通过 ✓  段数 {len(segs)}，帧数 {len(frames)}，"
          f"scale 峰值 {peak:.2f} / 目标 {tgt:.2f}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("proj")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--out", default=None, help="默认写到 <proj>/zoom.json")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        return selftest(a.proj)

    r = analyze(a.proj, a.fps)
    out = a.out or os.path.join(a.proj, "zoom.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False)
    print(f"→ {out}  ({len(r['frames'])} 帧)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
