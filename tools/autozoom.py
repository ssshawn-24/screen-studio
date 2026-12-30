#!/usr/bin/env python3
"""autozoom —— 从光标事件流生成平滑的 viewport 轨迹。

这是 Screen Studio 类产品的差异化核心：让人工智能"猜"出观众此刻该看哪里，
并且把这个猜测做成**不像机器**的运动。

**取景比例（aspect）与输出画布是两件事，必须分开**：
  - 取景比例决定每一帧裁多大一块窗口（vw:vh）。`scale` 是相对「以该比例能塞进
    源画面的最大矩形」（fit）的倍率：1× = 该比例下能看到的全部画面，2× = 再往里推一半。
  - 输出画布（1920×1080 / 1080×1920 / …）由 render.py 的 `--canvas` 或
    `settings.canvas` 决定，本文件完全不关心。同一份轨迹可以出横屏也可以出竖屏，
    只是内容框在画布里留的边不同。
  fit 的算法见 `fit_size()`：4:3 在 16:9 的源上会被高度限制住（1440×1080），
  9:16 则被宽度限制（607×1080）。所以倍率上限由「视口短边不低于 MIN_VIEW_PX」
  决定，而不是写死 16:9 那套数字。

流水线（与 README §7 一致）：
    1. 兴趣点提取   停留窗口（小范围 hover）/ 点击(click)
    2. 段生成       时间聚类 -> 兴趣框并集 -> 居中 + scale
    3. 抖动抑制     空间重叠合并 / 间隙桥接 / 最短段时长 / 迟滞
    4. 临界阻尼弹簧 240Hz 积分，零过冲，再采样到输出帧率
    5. 边界钳制     保证 viewport 不越出源图（否则露黑边）

输出 zoom.json，供渲染器逐帧查表。

用法:
    python tools/autozoom.py fixtures/p0-synthetic.ssproj
    python tools/autozoom.py fixtures/p0-synthetic.ssproj --aspect 4:3
    python tools/autozoom.py fixtures/p0-synthetic.ssproj --selftest
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import struct

EV_MAGIC = 0x53535201
EV_HEADER = struct.Struct("<IHHqiiII")
EV_REC = struct.Struct("<qb3xiiii4x")
KIND_CURSOR, KIND_BUTTON, KIND_GAP = 1, 2, 3

# --- 取景比例与倍率（产品规则的唯一出处，UI/渲染都从这里取值）--------------
MIN_ZOOM = 1.0
MAX_ZOOM = 4.0            # 硬上限（相对 fit 的倍率），防止在 4K 源上做出 8× 马赛克
MIN_VIEW_PX = 380         # 视口短边下限（源图像素）：再小的窗口放大后只剩糊字
AUTO_MAX_ZOOM = 2.0       # 自动缩放的默认上限；手动拖拽可以到 max_scale_for()

# --- 兴趣点 ---------------------------------------------------------------
STAY_REL = 0.07           # 停留半径 = 源宽的 7%（1920 → 134px）
DWELL_MIN_MS = 420        # 停留至少这么久才算兴趣点
DWELL_TRIM = 0.1          # 停顿框按 10/90 分位裁掉抖动尖峰
SPEED_TRIM = 120.0        # 窗口两端速度超过此值的样本算"刚到/刚走"，不计入停顿框
CLICK_CTX_W = 360         # 点击锚点的上下文框边长（源图像素）
CLUSTER_GAP_MS = 400      # 兴趣点间隔小于此值（且位置相邻）则并成一段
CLUSTER_DIST_REL = 0.14   # 相邻的判据：中心距 ≤ 源宽的 14%（= 2 倍停留半径）

# --- 段 -------------------------------------------------------------------
BOX_PAD_PX = 40           # 兴趣框外扩（固定部分）
BOX_PAD_REL = 0.06        # 兴趣框外扩（按自身尺寸的比例）
MERGE_MAX_GAP_MS = 6000   # 视口重叠的两段最远可以隔这么久还合并
MERGE_OVERLAP = 0.55      # 视口重叠比例（按较小视口归一）超过此值视为同一处
BRIDGE_GAP_MS = 2200      # 不合并但间隔小于此值：前段延长到后段，避免回弹到 1×
ZOOM_ENTER = 1.12         # 迟滞：段倍率低于此值不值得缩放
MIN_SEG_MS = 900          # 最短缩放段
LEAD_S = 0.30             # 段前提前量：弹簧要有时间落位（3τ ≈ 0.27s）
TAIL_S = 0.45             # 段后留白：人还在读，不要急着拉回全屏
SPRING_K = 130.0          # 临界阻尼弹簧刚度
SIM_HZ = 240              # 积分频率
MEDIAN_WIN = 5            # 速度中值滤波窗口，去瞬移尖峰


# --------------------------------------------------------------------------
# 取景比例
# --------------------------------------------------------------------------


def parse_aspect(v) -> tuple[float, float]:
    """'4:3' / '4x3' / [4, 3] / None -> (aw, ah)；(0, 0) 表示跟随源画面。"""
    if v is None or v == "" or v == "auto":
        return 0.0, 0.0
    if isinstance(v, (list, tuple)) and len(v) == 2:
        try:
            aw, ah = float(v[0]), float(v[1])
        except (TypeError, ValueError):
            return 0.0, 0.0
        return (aw, ah) if aw > 0 and ah > 0 else (0.0, 0.0)
    s = str(v).strip().lower().replace("×", "x").replace(":", "x").replace("/", "x")
    s = s.replace(" ", "")
    parts = [p for p in s.split("x") if p]
    try:
        aw, ah = float(parts[0]), float(parts[1])
    except (IndexError, ValueError):
        return 0.0, 0.0
    return (aw, ah) if aw > 0 and ah > 0 else (0.0, 0.0)


def fit_size(src_w: float, src_h: float, aw: float, ah: float) -> tuple[float, float]:
    """以 (aw, ah) 比例能塞进源画面的最大矩形。无效比例 = 整屏（跟随录制）。"""
    src_w, src_h = float(src_w), float(src_h)
    if not aw or not ah or aw <= 0 or ah <= 0:
        return src_w, src_h
    r = float(aw) / float(ah)
    if r >= src_w / src_h:               # 比源更宽：宽度顶满，上下裁
        return src_w, src_w / r
    return src_h * r, src_h              # 比源更窄：高度顶满，左右裁


def max_scale_for(fit_w: float, fit_h: float) -> float:
    """倍率硬上限：视口短边不低于 MIN_VIEW_PX（这条规则与画面比例无关）。"""
    return max(MIN_ZOOM * 1.05, min(MAX_ZOOM, min(fit_w, fit_h) / MIN_VIEW_PX))


def canvas_size(src_w: int, src_h: int, fit_w: float, fit_h: float) -> tuple[int, int]:
    """没显式指定画布时给一个默认画布：短边沿用录制的短边，另一边按取景比例推。

    取景 = 源比例时结果就是录制分辨率（与旧版一致）；取景 9:16 时得到 1080×1920，
    而不是把竖屏内容硬塞进 1920×1080 里左右露背景。显式 canvas 永远优先。
    """
    short = min(src_w, src_h)
    if fit_w >= fit_h:
        w, h = int(round(short * fit_w / fit_h)), short
    else:
        w, h = short, int(round(short * fit_h / fit_w))
    return max(2, w & ~1), max(2, h & ~1)


def content_rect(cw: int, ch: int, aspect: float, pad: int) -> tuple[int, int, int, int]:
    """内容区的 (w, h, ox, oy)：按**取景比例**居中排版，四周留 pad。

    这里跟的是取景比例，不是画布比例，也不是录制分辨率：画布 1920×1080 +
    取景 4:3 时，内容区就是 4:3（1440×1080），左右露背景。两条渲染路径与
    编辑器共用这一份算法，避免三处各推一套。
    """
    w = cw - 2 * pad
    h = int(round(w / aspect))
    if h > ch - 2 * pad:
        h = ch - 2 * pad
        w = int(round(h * aspect))
    return w, h, (cw - w) // 2, (ch - h) // 2


def auto_max_scale(fit_w: float, fit_h: float) -> float:
    """自动缩放用的上限：在 AUTO_MAX_ZOOM 与硬上限里取小。"""
    return min(AUTO_MAX_ZOOM, max_scale_for(fit_w, fit_h))


def resolve_aspect(proj: dict, override=None) -> tuple[float, float]:
    """取景比例：命令行 > project.json settings.zoom.aspect > 跟随录制。"""
    if override is not None:
        return parse_aspect(override)
    settings = proj.get("settings") or {}
    return parse_aspect((settings.get("zoom") or {}).get("aspect"))


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _q(vals, q: float) -> float:
    """分位数（最近秩），用来裁掉停留窗口里的抖动尖峰。"""
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


# --------------------------------------------------------------------------
# 读取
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


def cursor_speeds(cursor) -> list[float]:
    speeds = [0.0]
    for i in range(1, len(cursor)):
        dt = cursor[i][0] - cursor[i - 1][0]
        if dt <= 0:
            speeds.append(0.0)
            continue
        dx = cursor[i][1] - cursor[i - 1][1]
        dy = cursor[i][2] - cursor[i - 1][2]
        speeds.append(math.hypot(dx, dy) / dt)
    return median_filter(speeds, MEDIAN_WIN)


# --------------------------------------------------------------------------
# 1. 兴趣点
# --------------------------------------------------------------------------


def extract_interest(cursor, clicks, src_w: float):
    """光标 → 兴趣窗口列表。

    判据是「**在一个小方框里待够久**」而不是单纯的低速：读字时手会以 200px/s
    左右抖动，按速度阈值会被当成移动，按"停留半径"就稳定识别为一个兴趣点。
    每个兴趣点带自己的时间窗与 bbox，后面的段直接由 bbox 并集算出，不再靠
    "点的加权重心"猜中心——重心会被采样密度和远处的瞬移点带偏（旧版的
    `center (884,270)` 就是这么来的）。

    返回 [{"t0","t1","x","y","box":(x0,y0,x1,y1),"kind"}]
    """
    points = []
    radius = max(60.0, STAY_REL * src_w)
    speeds = cursor_speeds(cursor)
    n = len(cursor)
    i = 0
    while i < n:
        bx0 = bx1 = cursor[i][1]
        by0 = by1 = cursor[i][2]
        j = i
        while j + 1 < n:
            nx, ny = cursor[j + 1][1], cursor[j + 1][2]
            if (max(bx1, nx) - min(bx0, nx) > radius
                    or max(by1, ny) - min(by0, ny) > radius):
                break
            j += 1
            bx0, bx1 = min(bx0, nx), max(bx1, nx)
            by0, by1 = min(by0, ny), max(by1, ny)
        # 窗口两端的高速样本是"刚到达 / 刚开始离开"的过渡，留在框里会把中心带偏
        p0, p1 = i, j
        while p0 < p1 and speeds[p0] > SPEED_TRIM:
            p0 += 1
        while p1 > p0 and speeds[p1] > SPEED_TRIM:
            p1 -= 1
        t0, t1 = cursor[p0][0], cursor[p1][0]
        if (t1 - t0) * 1000.0 >= DWELL_MIN_MS:
            seg = cursor[p0:p1 + 1]
            xs = [p[1] for p in seg]
            ys = [p[2] for p in seg]
            x0, x1 = _q(xs, DWELL_TRIM), _q(xs, 1.0 - DWELL_TRIM)
            y0, y1 = _q(ys, DWELL_TRIM), _q(ys, 1.0 - DWELL_TRIM)
            points.append({"t0": t0, "t1": t1, "x": (x0 + x1) / 2,
                           "y": (y0 + y1) / 2, "box": (x0, y0, x1, y1),
                           "kind": "dwell"})
        i = j + 1

    # 点击：锚点权重最高，上下文框给足周围一小片，保证按钮/菜单落在画面里
    half = CLICK_CTX_W / 2.0
    for (t, x, y) in clicks:
        points.append({"t0": t, "t1": t, "x": x, "y": y,
                       "box": (x - half, y - half, x + half, y + half),
                       "kind": "click"})
    points.sort(key=lambda p: p["t0"])
    return points


# --------------------------------------------------------------------------
# 2+3. 段生成与抖动抑制
# --------------------------------------------------------------------------


def _seg_from_box(box, t0: float, t1: float, src_w, src_h, fit_w, fit_h,
                  max_scale: float, hits: int = 1) -> dict:
    """兴趣框 -> 一个缩放段：中心取框中心，倍率取"框刚好塞满视口"。"""
    bx0, by0, bx1, by1 = box
    bw0, bh0 = bx1 - bx0, by1 - by0
    bw = bw0 + 2.0 * (BOX_PAD_PX + bw0 * BOX_PAD_REL)
    bh = bh0 + 2.0 * (BOX_PAD_PX + bh0 * BOX_PAD_REL)
    scale = _clamp(min(fit_w / max(bw, 1.0), fit_h / max(bh, 1.0)),
                   MIN_ZOOM, max_scale)
    # 段中心必须让 viewport 留在源图内：否则弹簧从第一帧起就朝画面外加速，
    # 前几百毫秒的轨迹全是钳制后的贴边状态。编辑器拖拽也走同一套钳制。
    half_w = fit_w / (2.0 * scale)
    half_h = fit_h / (2.0 * scale)
    cx = _clamp((bx0 + bx1) / 2.0, half_w, src_w - half_w)
    cy = _clamp((by0 + by1) / 2.0, half_h, src_h - half_h)
    return {"t0": t0, "t1": t1, "cx": cx, "cy": cy, "scale": scale,
            "box": [bx0, by0, bx1, by1], "hits": hits}


def _vport(s: dict, fit_w: float, fit_h: float) -> tuple:
    vw, vh = fit_w / s["scale"], fit_h / s["scale"]
    return s["cx"] - vw / 2.0, s["cy"] - vh / 2.0, s["cx"] + vw / 2.0, s["cy"] + vh / 2.0


def _overlap_ratio(a: dict, b: dict, fit_w: float, fit_h: float) -> float:
    """两个段视口的交集 / 较小者面积。同一处停留 = 视口基本重合。"""
    ax0, ay0, ax1, ay1 = _vport(a, fit_w, fit_h)
    bx0, by0, bx1, by1 = _vport(b, fit_w, fit_h)
    iw = min(ax1, bx1) - max(ax0, bx0)
    ih = min(ay1, by1) - max(ay0, by0)
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    small = min((ax1 - ax0) * (ay1 - ay0), (bx1 - bx0) * (by1 - by0))
    return inter / small if small > 0 else 0.0


def build_segments(points, duration, src_w, src_h, fit_w, fit_h,
                   max_scale: float) -> list[dict]:
    if not points:
        return []

    # 2. 时间聚类：既要挨得近，也要**在屏幕上挨得近**。只看时间会把
    #    "左上角看一眼 → 右侧停 7 秒 → 右下角看一眼"串成一段，框横跨整屏、
    #    倍率被压到 1.0 然后整段丢弃（旧版就是这么丢掉实拍里所有缩放的）。
    cluster_dist = max(120.0, CLUSTER_DIST_REL * src_w)
    clusters = []
    cur = [points[0]]
    for p in points[1:]:
        prev_end = max(q["t1"] for q in cur)
        cx = sum(q["x"] for q in cur) / len(cur)
        cy = sum(q["y"] for q in cur) / len(cur)
        near = math.hypot(p["x"] - cx, p["y"] - cy) <= cluster_dist
        if (p["t0"] - prev_end) * 1000.0 <= CLUSTER_GAP_MS and near:
            cur.append(p)
        else:
            clusters.append(cur)
            cur = [p]
    clusters.append(cur)

    segs = []
    for cl in clusters:
        box = (min(p["box"][0] for p in cl), min(p["box"][1] for p in cl),
               max(p["box"][2] for p in cl), max(p["box"][3] for p in cl))
        segs.append(_seg_from_box(box, cl[0]["t0"], max(p["t1"] for p in cl),
                                  src_w, src_h, fit_w, fit_h, max_scale,
                                  hits=len(cl)))

    # 3a. 空间合并：视口重叠且间隔不大 -> 同一处，并成一段（重新按并集算倍率）
    for _ in range(4):
        changed = False
        out = []
        for s in segs:
            if (out and (s["t0"] - out[-1]["t1"]) * 1000.0 <= MERGE_MAX_GAP_MS
                    and _overlap_ratio(out[-1], s, fit_w, fit_h) >= MERGE_OVERLAP):
                m = out[-1]
                box = (min(m["box"][0], s["box"][0]), min(m["box"][1], s["box"][1]),
                       max(m["box"][2], s["box"][2]), max(m["box"][3], s["box"][3]))
                out[-1] = _seg_from_box(box, m["t0"], max(m["t1"], s["t1"]),
                                        src_w, src_h, fit_w, fit_h, max_scale,
                                        hits=m["hits"] + s["hits"])
                changed = True
            else:
                out.append(s)
        segs = out
        if not changed:
            break

    # 3b. 迟滞：倍率太低的段不值得缩放（拉一下又回去比不动更晃）
    segs = [s for s in segs if s["scale"] >= ZOOM_ENTER]

    # 3c. 最短段 + 前后留白（提前量让弹簧在兴趣点开始前就落位）
    for s in segs:
        span = (s["t1"] - s["t0"]) * 1000.0
        if span < MIN_SEG_MS:
            mid = (s["t0"] + s["t1"]) / 2.0
            half = MIN_SEG_MS / 2000.0
            s["t0"], s["t1"] = mid - half, mid + half
        s["t0"] = max(0.0, s["t0"] - LEAD_S)
        s["t1"] = min(duration, s["t1"] + TAIL_S)
        s["t0"] = round(s["t0"], 3)
        s["t1"] = round(s["t1"], 3)
        s["cx"] = round(s["cx"], 2)
        s["cy"] = round(s["cy"], 2)
        s["scale"] = round(s["scale"], 4)

    # 3d. 间隔桥接：两段看得是同一片区域、又只隔一小会儿，就让前段一直撑到
    #     后段开始，中间不做"缩回全屏再推近"——那是最显机器的呼吸感。
    #     隔着大半屏的两段不桥接：那不是同一处，该老老实实拉回全屏再推。
    for a, b in zip(segs, segs[1:]):
        gap = (b["t0"] - a["t1"]) * 1000.0
        if 0.0 <= gap <= BRIDGE_GAP_MS and _overlap_ratio(a, b, fit_w, fit_h) >= 0.12:
            a["t1"] = b["t0"]

    # 3e. 段之间不许重叠（拓展最短段后可能顶到一起），重叠处取中点切分
    for a, b in zip(segs, segs[1:]):
        if a["t1"] > b["t0"]:
            mid = (a["t1"] + b["t0"]) / 2.0
            a["t1"], b["t0"] = round(mid, 3), round(mid, 3)
    return segs


# --------------------------------------------------------------------------
# 4. 弹簧平滑
# --------------------------------------------------------------------------


def spring_track(segments, duration, out_w, out_h, fit_w=None, fit_h=None):
    """在 SIM_HZ 上积分，返回 240Hz 的 [(cx, cy, scale)]。

    fit_w/fit_h 是"取景比例下能塞进源画面的最大矩形"（见 fit_size）。缺省等于
    源画面，即取景比例跟随录制——此时行为与旧版完全一致。
    """
    fit_w = float(out_w if fit_w is None else fit_w)
    fit_h = float(out_h if fit_h is None else fit_h)
    n = int(duration * SIM_HZ) + 1
    if n <= 0:
        return []
    c = 2.0 * math.sqrt(SPRING_K)
    dt = 1.0 / SIM_HZ

    # 目标视口：段内指向段中心，段外回到"该比例的全画面"
    targets = [(out_w / 2.0, out_h / 2.0, MIN_ZOOM)] * n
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
        vw = fit_w / max(x[2], 1e-6)
        vh = fit_h / max(x[2], 1e-6)
        cx = min(max(x[0], vw / 2.0), out_w - vw / 2.0)
        cy = min(max(x[1], vh / 2.0), out_h - vh / 2.0)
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
# 焦点质量指标（selftest 与命令行都打印，改参数前后可直接对比）
# --------------------------------------------------------------------------


def focus_metrics(frames, cursor, dwells, fit_w, fit_h, settle_s: float = 0.30) -> dict:
    """在"人确实停在那里"的帧上量三件事：偏了多少、有没有丢出画面、抖几下。

    - err:   视口中心到光标的距离 / 视口短边的一半（0 = 正中，1 = 贴边）
    - cover: 光标落在视口内的帧占比
    - swings: 倍率曲线方向反转次数（一次推近+拉回算 2 次，越低越稳）
    """
    if not frames or not cursor:
        return {"err": 0.0, "cover": 1.0, "swings": 0, "n": 0}

    def nearest(t):
        """cursor 按时间升序，二分取最接近 t 的样本。"""
        lo, hi = 0, len(cursor) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if cursor[mid][0] < t:
                lo = mid + 1
            else:
                hi = mid
        return cursor[lo][1], cursor[lo][2]

    errs, inside, n = [], 0, 0
    for fr in frames:
        t = fr[0]
        hit = None
        for (a, b) in dwells:
            if a + settle_s <= t <= b:
                hit = (a, b)
                break
        if hit is None:
            continue
        px, py = nearest(t)
        vw, vh = fit_w / fr[3], fit_h / fr[3]
        errs.append(math.hypot(px - fr[1], py - fr[2]) / (min(vw, vh) / 2.0))
        if abs(px - fr[1]) <= vw / 2.0 and abs(py - fr[2]) <= vh / 2.0:
            inside += 1
        n += 1
    if not n:
        return {"err": 0.0, "cover": 1.0, "swings": _swings(frames), "n": 0}
    errs.sort()
    return {
        "err": statistics.median(errs),
        "p90": errs[int(0.9 * (len(errs) - 1))],
        "cover": inside / n,
        "swings": _swings(frames),
        "n": n,
    }


def _swings(frames, eps: float = 0.004) -> int:
    """倍率曲线的方向反转次数（小于 eps 的逐帧变化当噪声忽略）。"""
    dirn, swings = 0, 0
    for i in range(1, len(frames)):
        d = frames[i][3] - frames[i - 1][3]
        if abs(d) < eps:
            continue
        s = 1 if d > 0 else -1
        if dirn and s != dirn:
            swings += 1
        dirn = s
    return swings


# --------------------------------------------------------------------------


def analyze(proj_path: str, fps: int, aspect=None, verbose: bool = True):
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

    aw, ah = resolve_aspect(proj, aspect)
    fit_w, fit_h = fit_size(out_w, out_h, aw, ah)
    zmax = auto_max_scale(fit_w, fit_h)

    cursor, clicks = [], []
    for (t, kind, a, b, c, d) in evs:
        tv = (t - vt0) / 1e6
        if tv < 0 or tv > duration:
            continue
        if kind == KIND_CURSOR:
            cursor.append((tv, a - vs["x"], b - vs["y"]))
        elif kind == KIND_BUTTON and b == 1:  # down
            clicks.append((tv, c - vs["x"], d - vs["y"]))

    points = extract_interest(cursor, clicks, out_w)
    segs = build_segments(points, duration, out_w, out_h, fit_w, fit_h, zmax)
    track = spring_track(segs, duration, out_w, out_h, fit_w, fit_h)
    frames = sample_track(track, duration, fps)

    dwells = [(p["t0"], p["t1"]) for p in points if p["kind"] == "dwell"]
    metrics = focus_metrics(frames, cursor, dwells, fit_w, fit_h)

    if verbose:
        asp_txt = f"{aw:g}:{ah:g}" if aw and ah else "跟随录制"
        print(f"录制 {duration:.2f}s，光标样本 {len(cursor)}，点击 {len(clicks)}，"
              f"取景比例 {asp_txt} → fit {fit_w:.0f}×{fit_h:.0f}"
              f"（倍率上限 自动 {zmax:.2f} / 手动 {max_scale_for(fit_w, fit_h):.2f}）")
        print(f"兴趣点 {len(points)} 个 → 缩放段 {len(segs)} 段")
        for s in segs:
            print(f"  {s['t0']:6.2f}s → {s['t1']:6.2f}s  "
                  f"scale {s['scale']:.2f}  center ({s['cx']:.0f},{s['cy']:.0f})  "
                  f"box {[round(v) for v in s['box']]}  hits {s['hits']}")
        sc = [f[3] for f in frames]
        if sc:
            print(f"viewport: scale {min(sc):.2f} ~ {max(sc):.2f}，"
                  f"平均 {sum(sc) / len(sc):.2f}")
        if metrics["n"]:
            print(f"焦点质量: 中心误差中位 {metrics['err']:.2f} / p90 {metrics['p90']:.2f}"
                  f"（视口短边为单位），光标在视口内 {metrics['cover'] * 100:.1f}%，"
                  f"倍率反转 {metrics['swings']} 次（{metrics['n']} 帧）")

    return {
        "fps": fps, "durationUs": int(duration * 1e6),
        "width": out_w, "height": out_h,
        "aspect": [aw, ah] if aw and ah else [out_w, out_h],
        "segments": segs, "frames": frames,
    }


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------


def selftest(proj_path: str) -> int:
    """合成 fixture 的场景是已知的：逐条断言段、钳制、过冲与焦点精度。"""
    fps = 60
    r = analyze(proj_path, fps, verbose=True)
    segs, frames = r["segments"], r["frames"]
    aw, ah = r["aspect"]
    fit_w, fit_h = fit_size(r["width"], r["height"], aw, ah)
    zmax = auto_max_scale(fit_w, fit_h)
    fails = []

    if not (1 <= len(segs) <= 8):
        fails.append(f"段数 {len(segs)} 不合理（期望 1~8）")

    for s in segs:
        if not (MIN_ZOOM <= s["scale"] <= zmax + 1e-6):
            fails.append(f"scale {s['scale']} 越界（上限 {zmax:.2f}）")
        hw, hh = fit_w / (2 * s["scale"]), fit_h / (2 * s["scale"])
        if s["cx"] - hw < -1 or s["cx"] + hw > r["width"] + 1:
            fails.append(f"段中心 {s['cx']} 导致 viewport 横向越界")

    # 视口比例必须等于取景比例（画布比例是另一回事，别混）
    for (t, cx, cy, sc) in frames:
        w, h = fit_w / sc, fit_h / sc
        if abs(w / h - aw / ah) > 0.01:
            fails.append(f"t={t} 视口比例 {w / h:.4f} ≠ 取景比例 {aw / ah:.4f}")
            break
        if cx - w / 2 < -0.5 or cx + w / 2 > r["width"] + 0.5:
            fails.append(f"t={t} viewport 横向越界 cx={cx} w={w:.1f}")
            break
        if cy - h / 2 < -0.5 or cy + h / 2 > r["height"] + 0.5:
            fails.append(f"t={t} viewport 纵向越界 cy={cy} h={h:.1f}")
            break

    # 弹簧不得过冲
    peak = max((f[3] for f in frames), default=1.0)
    tgt = max((s["scale"] for s in segs), default=1.0)
    if peak > tgt + 0.02:
        fails.append(f"弹簧过冲：峰值 {peak:.3f} > 目标 {tgt:.3f}")

    # 焦点精度：合成场景里"人停在哪里"是已知的，停住之后视口必须对着它
    with open(os.path.join(proj_path, "project.json"), encoding="utf-8") as f:
        proj = json.load(f)
    rec = proj["recordings"][0]
    vs = rec["source"]["virtualScreen"]
    evs = read_events(os.path.join(proj_path, "media", rec["id"], "events.bin"))
    vt0 = rec.get("videoT0Us") or rec.get("captureStartUs") or 0
    cursor = [((t - vt0) / 1e6, a - vs["x"], b - vs["y"])
              for (t, kind, a, b, c, d) in evs if kind == KIND_CURSOR]
    cursor = [c for c in cursor if c[0] >= 0]
    dwells = [(p["t0"], p["t1"]) for p in extract_interest(cursor, [], r["width"])
              if p["kind"] == "dwell"]
    m = focus_metrics(frames, cursor, dwells, fit_w, fit_h)
    if m["n"]:
        if m["err"] > 0.45:
            fails.append(f"焦点误差过大：中位 {m['err']:.2f}（>0.45 视口短边）")
        if m["cover"] < 0.95:
            fails.append(f"光标落在视口内的帧只有 {m['cover'] * 100:.1f}%（<95%）")

    if fails:
        print("selftest 失败:")
        for f in fails:
            print("  ✗", f)
        return 1
    print(f"selftest 通过 ✓  段数 {len(segs)}，帧数 {len(frames)}，"
          f"scale 峰值 {peak:.2f} / 目标 {tgt:.2f}，焦点误差 {m['err']:.2f}，"
          f"覆盖率 {m['cover'] * 100:.0f}%")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("proj")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--aspect", default=None,
                    help="取景比例 4:3 / 1:1 / 9:16 …；缺省读 project.json settings.zoom.aspect")
    ap.add_argument("--out", default=None, help="默认写到 <proj>/zoom.json")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        return selftest(a.proj)

    r = analyze(a.proj, a.fps, a.aspect)
    out = a.out or os.path.join(a.proj, "zoom.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False)
    print(f"→ {out}  ({len(r['frames'])} 帧)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
