#!/usr/bin/env python3
"""autozoom —— 从光标事件流生成平滑、有呼吸感的智能 viewport 轨迹。

核心设计（对标 Screen Studio 的智能相机）：
  1. **三种跟焦模式**：
     - `smart`（默认，智能点击跟随）：点击优先推近、长停顿柔和给焦、片头片尾
       自动忽略杂项切窗/停录点击、远距离切点回全景过门、放大期启用死区柔和跟焦；
     - `clicks`（仅点击缩放）：只在真实点击附近推近，平时稳守 1× 全景；
     - `follow`（柔和全程跟焦）：全程轻度放大（~1.48×）并按宽死区丝滑跟着鼠标走，
       点击时柔和推近一点。
  2. **放大期死区 + 预判跟焦**：
     离线渲染可以看到未来 +0.10s 的鼠标位置，在视口中央划出 ±22%–24% 的稳定死区：
     鼠标在死区内微动时镜头纹丝不动；一旦移向边缘，镜头顺滑平移跟焦，把鼠标出画率
     压到接近 0%。用户手动拖过的段（`manual=True`）严格锁定手调中心，不抢控制权。
  3. **离开即松手 + 远距回全景呼吸感**：
     点击后检测鼠标何时真正离开目标区，人走了就顺滑收尾不再傻盯空画面；
     跨大半屏切换时不硬锁 2× 猛甩，改为拉回全景或弧线略退过门。
  4. **取景比例（aspect）与输出画布完全解耦**：
     倍率上限仍按视口短边 ≥ MIN_VIEW_PX 算，编辑器与 CPU/GPU 渲染共用同一套几何函数。

用法:
    python tools/autozoom.py fixtures/p0-synthetic.ssproj
    python tools/autozoom.py fixtures/p0-synthetic.ssproj --mode smart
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

ZOOM_MODES = ("smart", "clicks", "follow")
DEFAULT_MODE = "smart"

# --- 取景比例与倍率（产品规则的唯一出处，UI/渲染都从这里取值）--------------
MIN_ZOOM = 1.0
MAX_ZOOM = 8.0            # 手动硬上限：支持深度放大看清细小图标/文字（如 1080p 下可到 8×）
MIN_VIEW_PX = 120         # 视口单边像素下限（手动自由拉框最低 120px，防止拉成极小点）
AUTO_MAX_ZOOM = 2.0       # 自动缩放的默认上限；手动拖拽可到 max_scale_for()（最高 8×）
CLICK_TARGET_ZOOM = 1.85  # 单次点击的舒适放大倍率（不盲目全顶死 2.0×）
DWELL_TARGET_ZOOM = 1.55  # 纯长停顿（无点击）的柔和放大倍率
FOLLOW_BASE_ZOOM = 1.48   # follow 模式的基础跟焦倍率

# --- 兴趣点与噪声过滤 -----------------------------------------------------
STAY_REL = 0.07           # 停留半径 = 源宽的 7%（1920 → 134px）
DWELL_MIN_MS = 420        # 兼容外部调用的基础停留阈值
SMART_DWELL_MIN_MS = 1350 # smart 模式：无点击的纯停留须待够 1.35s 才单独起段
DWELL_TRIM = 0.1          # 停顿框按 10/90 分位裁掉抖动尖峰
SPEED_TRIM = 120.0        # 窗口两端速度超过此值的样本算"刚到/刚走"，不计入停顿框
CLICK_CTX_W = 420         # 点击锚点的上下文框边长（源图像素，给足按钮/菜单留白）
CLUSTER_GAP_MS = 450      # 兴趣点间隔小于此值（且位置相邻）则并成一段
CLUSTER_DIST_REL = 0.16   # 相邻的判据：中心距 ≤ 源宽的 16%

# 片头/片尾杂项点击过滤（开始录制 / 切任务栏 / 点停止录制按钮）
INTRO_IGNORE_S = 0.25     # 片头 0.25s 内且鼠标马上移走的点击视为开录残余
OUTRO_IGNORE_S = 0.85     # 片尾最后 0.85s 的点击视为点停止按钮，让画面优雅回全景
OUTRO_EDGE_S = 1.60       # 片尾 1.6s 内贴近顶部/底部边缘（任务栏/标题栏）的切窗点击

# --- 段与节奏 -------------------------------------------------------------
BOX_PAD_PX = 48           # 兴趣框外扩（固定部分）
BOX_PAD_REL = 0.08        # 兴趣框外扩（按自身尺寸的比例）
MERGE_MAX_GAP_MS = 2600   # 同一处多次操作允许合并的最大间隔（不再 6s 死锁）
MERGE_OVERLAP = 0.60      # 视口重叠比例（按较小视口归一）超过此值视为同一处
BRIDGE_GAP_MS = 1200      # 较近区域短间隙才桥接，避免远距离硬连锁死 2×
BRIDGE_OVERLAP = 0.25     # 桥接要求视口有一定重叠（跨大半屏一律先回全景过门）
ZOOM_ENTER = 1.15         # 迟滞：倍率太低不值得缩放
MIN_SEG_MS = 750          # 最短缩放段（离开检测触发时允许优雅收尾，不再僵硬滞留）
LEAD_S = 0.34             # 点击/兴趣点前提前量：镜头起势与鼠标抵达同步
TAIL_DEFAULT_S = 0.45     # 鼠标未离开时的段后留白
TAIL_AFTER_LEAVE_S = 0.14 # 鼠标明显移离目标后的快速收尾余量
LEAVE_DIST_REL = 0.22     # 离开判据：鼠标离点击/兴趣框中心超过源宽 22%

# --- 弹簧与死区跟焦 -------------------------------------------------------
SPRING_K_POS = 115.0      # 位移弹簧刚度（跟手不拖尾，零过冲）
SPRING_K_SCALE = 58.0     # 缩放弹簧刚度（更有电影缓入缓出呼吸感，零过冲）
SPRING_K = SPRING_K_POS   # 兼容旧引用
SIM_HZ = 240              # 积分频率
MEDIAN_WIN = 5            # 速度中值滤波窗口，去瞬移尖峰
LOOKAHEAD_S = 0.14        # 离线前瞻 140ms：相机预判鼠标走势，消除滞后感
CURSOR_SMOOTH_TAU = 0.035 # 跟焦用光标低通滤波时间常数，滤除手抖
DEADZONE_REL = 0.20       # 舒适死区半宽/半高（占视口比例，中央 40% 内纹丝不动）
FOLLOW_DEADZONE_REL = 0.22
ARC_PAN_DIST_REL = 0.40   # 相邻段直接切换且跨越 >40% fit 宽时注入弧线略退过门


# --------------------------------------------------------------------------
# 取景比例与模式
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


def normalize_mode(v) -> str:
    s = str(v or "").strip().lower()
    return s if s in ZOOM_MODES else DEFAULT_MODE


def resolve_mode(proj: dict, override=None) -> str:
    """跟焦模式：命令行 > project.json settings.zoom.mode > smart。"""
    if override:
        return normalize_mode(override)
    settings = proj.get("settings") or {}
    return normalize_mode((settings.get("zoom") or {}).get("mode"))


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
    """手动倍率上限：视口短边不低于 MIN_VIEW_PX（120px），最高 MAX_ZOOM（8×）。"""
    return max(MIN_ZOOM * 1.05, min(MAX_ZOOM, min(fit_w, fit_h) / MIN_VIEW_PX))


def seg_viewport(seg: dict, fit_w: float, fit_h: float,
                 src_w: float, src_h: float) -> tuple[float, float]:
    """返回单个缩放段的视口宽高 (vw, vh)。

    若段自带自定义 vw/vh（用户独立拉过宽或高），直接用段内尺寸；
    否则按全局取景比例 fit / scale 计算（向后兼容旧 zoom.json）。
    """
    vw_raw, vh_raw = seg.get("vw"), seg.get("vh")
    if vw_raw and vh_raw:
        try:
            vw = _clamp(float(vw_raw), float(MIN_VIEW_PX), float(src_w))
            vh = _clamp(float(vh_raw), float(MIN_VIEW_PX), float(src_h))
            return vw, vh
        except (TypeError, ValueError):
            pass
    sc = max(float(seg.get("scale", 1.0)), 1e-6)
    return _clamp(fit_w / sc, float(MIN_VIEW_PX), float(src_w)), _clamp(
        fit_h / sc, float(MIN_VIEW_PX), float(src_h))


def frame_viewport(fr, fit_w: float, fit_h: float) -> tuple[float, float]:
    """从逐帧查表记录 [t, cx, cy, scale(, vw, vh)] 取该帧视口宽高。"""
    if len(fr) >= 6 and fr[4] and fr[5]:
        return float(fr[4]), float(fr[5])
    sc = max(float(fr[3]), 1e-6)
    return fit_w / sc, fit_h / sc


def canvas_size(src_w: int, src_h: int, fit_w: float, fit_h: float) -> tuple[int, int]:
    """没显式指定画布时给一个默认画布：短边沿用录制的短边，另一边按取景比例推。"""
    short = min(src_w, src_h)
    if fit_w >= fit_h:
        w, h = int(round(short * fit_w / fit_h)), short
    else:
        w, h = short, int(round(short * fit_h / fit_w))
    return max(2, w & ~1), max(2, h & ~1)


def content_rect(cw: int, ch: int, aspect: float, pad: int) -> tuple[int, int, int, int]:
    """内容区的 (w, h, ox, oy)：按**取景比例**居中排版，四周留 pad。"""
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


def _cursor_at(cursor, t: float) -> tuple[float, float] | None:
    if not cursor:
        return None
    lo, hi = 0, len(cursor) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if cursor[mid][0] < t:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        return cursor[0][1], cursor[0][2]
    a, b = cursor[lo - 1], cursor[lo]
    span = b[0] - a[0]
    k = 0.0 if span <= 0 else _clamp((t - a[0]) / span, 0.0, 1.0)
    return a[1] + (b[1] - a[1]) * k, a[2] + (b[2] - a[2]) * k


def _cursor_leave_time(cursor, t_after: float, cx: float, cy: float,
                       dist_px: float, max_wait: float = 0.9) -> float | None:
    """找到 t_after 之后鼠标首次离开 (cx, cy) 超过 dist_px 的时刻。"""
    if not cursor:
        return None
    lo, hi = 0, len(cursor)
    while lo < hi:
        mid = (lo + hi) // 2
        if cursor[mid][0] < t_after:
            lo = mid + 1
        else:
            hi = mid
    t_end = t_after + max_wait
    for i in range(lo, len(cursor)):
        t, x, y = cursor[i]
        if t > t_end:
            break
        if math.hypot(x - cx, y - cy) >= dist_px:
            return t
    return None


def _filter_clicks(clicks, cursor, duration: float, src_w: float, src_h: float):
    """过滤明显不是演示重点的片头/片尾杂项点击（如刚点开始录制、末尾切任务栏/点停止）。"""
    if not clicks or duration <= 2.0:
        return list(clicks)
    out = []
    leave_px = max(180.0, LEAVE_DIST_REL * src_w)
    for (t, x, y) in clicks:
        # 片尾 0.85s 内：绝大多数是点「停止录制」按钮
        if duration - t <= OUTRO_IGNORE_S:
            continue
        # 片尾 1.6s 内贴近任务栏（底边 >93%）或顶栏（<6%）：通常是切回录屏软件准备停止
        if duration - t <= OUTRO_EDGE_S and (y >= src_h * 0.93 or y <= src_h * 0.06):
            continue
        # 片头 0.25s 内且鼠标马上甩走：通常是刚点完「开始录制」按钮的残留点击
        if t <= INTRO_IGNORE_S:
            leave_t = _cursor_leave_time(cursor, t, x, y, leave_px, max_wait=0.45)
            if leave_t is not None and (leave_t - t) < 0.38:
                continue
        out.append((t, x, y))
    return out


# --------------------------------------------------------------------------
# 1. 兴趣点
# --------------------------------------------------------------------------


def extract_interest(cursor, clicks, src_w: float,
                     dwell_min_ms: float = DWELL_MIN_MS,
                     include_dwells: bool = True,
                     src_h: float | None = None):
    """光标 + 点击 → 兴趣窗口列表。

    返回 [{"t0","t1","x","y","box":(x0,y0,x1,y1),"kind"}]
    """
    points = []
    if include_dwells and cursor:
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
                bx0, bx1 = min(bx0, nx), max(bx0, nx)
                by0, by1 = min(by0, ny), max(by0, ny)
            p0, p1 = i, j
            while p0 < p1 and speeds[p0] > SPEED_TRIM:
                p0 += 1
            while p1 > p0 and speeds[p1] > SPEED_TRIM:
                p1 -= 1
            t0, t1 = cursor[p0][0], cursor[p1][0]
            if (t1 - t0) * 1000.0 >= dwell_min_ms:
                seg = cursor[p0:p1 + 1]
                xs = [p[1] for p in seg]
                ys = [p[2] for p in seg]
                x0, x1 = _q(xs, DWELL_TRIM), _q(xs, 1.0 - DWELL_TRIM)
                y0, y1 = _q(ys, DWELL_TRIM), _q(ys, 1.0 - DWELL_TRIM)
                points.append({"t0": t0, "t1": t1, "x": (x0 + x1) / 2,
                               "y": (y0 + y1) / 2, "box": (x0, y0, x1, y1),
                               "kind": "dwell"})
            i = j + 1

    half = CLICK_CTX_W / 2.0
    h_lim = src_h if src_h and src_h > 0 else src_w
    for (t, x, y) in clicks:
        # 把点击上下文框钳在屏幕范围内，避免贴边点击凭空拉高 bbox 把合并倍率压崩
        x0, x1 = max(0.0, x - half), min(src_w, x + half)
        y0, y1 = max(0.0, y - half), min(h_lim, y + half)
        points.append({"t0": t, "t1": t, "x": x, "y": y,
                       "box": (x0, y0, x1, y1),
                       "kind": "click"})
    points.sort(key=lambda p: p["t0"])
    return points


# --------------------------------------------------------------------------
# 2+3. 段生成与智能节奏控制
# --------------------------------------------------------------------------


def _seg_from_box(box, t0: float, t1: float, src_w, src_h, fit_w, fit_h,
                  max_scale: float, hits: int = 1, has_click: bool = True) -> dict:
    """兴趣框 -> 一个缩放段：点击段用舒适强倍率，纯停留段用更柔和的倍率。"""
    bx0, by0, bx1, by1 = box
    bw0, bh0 = bx1 - bx0, by1 - by0
    bw = bw0 + 2.0 * (BOX_PAD_PX + bw0 * BOX_PAD_REL)
    bh = bh0 + 2.0 * (BOX_PAD_PX + bh0 * BOX_PAD_REL)
    cap = min(max_scale, CLICK_TARGET_ZOOM if has_click else DWELL_TARGET_ZOOM)
    scale = _clamp(min(fit_w / max(bw, 1.0), fit_h / max(bh, 1.0)),
                   MIN_ZOOM, max(MIN_ZOOM, cap))
    half_w = fit_w / (2.0 * scale)
    half_h = fit_h / (2.0 * scale)
    cx = _clamp((bx0 + bx1) / 2.0, half_w, src_w - half_w)
    cy = _clamp((by0 + by1) / 2.0, half_h, src_h - half_h)
    return {"t0": t0, "t1": t1, "cx": cx, "cy": cy, "scale": scale,
            "box": [bx0, by0, bx1, by1], "hits": hits, "hasClick": has_click}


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


def _build_follow_segments(clicks, cursor, duration: float, src_w: float, src_h: float,
                           fit_w: float, fit_h: float, max_scale: float) -> list[dict]:
    """柔和全程跟焦模式：整体轻度放大配合死区丝滑跟焦，点击处略微再推近一点。"""
    if duration <= 0.1:
        return []
    base_scale = _clamp(FOLLOW_BASE_ZOOM, MIN_ZOOM, max_scale)
    click_scale = _clamp(CLICK_TARGET_ZOOM, base_scale, max_scale)
    p0 = _cursor_at(cursor, min(0.2, duration / 2)) if cursor else None
    init_x, init_y = p0 if p0 else (src_w / 2.0, src_h / 2.0)

    # 先按点击建局部加强段，再把空隙用基础跟焦段填满（片尾最后 0.6s 平滑退回全景）
    outro_t = max(0.0, duration - 0.65) if duration > 3.0 else duration
    half_c = CLICK_CTX_W / 2.0
    click_segs = []
    for (ct, cx, cy) in clicks:
        if ct > outro_t:
            continue
        t0 = max(0.0, ct - LEAD_S)
        leave_t = _cursor_leave_time(cursor, ct, cx, cy, max(160.0, LEAVE_DIST_REL * src_w), 1.2)
        t1 = min(outro_t, (leave_t + TAIL_AFTER_LEAVE_S) if leave_t else (ct + 1.1))
        t1 = max(t1, min(outro_t, t0 + MIN_SEG_MS / 1000.0))
        box = (cx - half_c, cy - half_c, cx + half_c, cy + half_c)
        s = _seg_from_box(box, round(t0, 3), round(t1, 3), src_w, src_h, fit_w, fit_h,
                          click_scale, hits=1, has_click=True)
        if click_segs and s["t0"] <= click_segs[-1]["t1"] + 0.3:
            prev = click_segs[-1]
            if math.hypot(s["cx"] - prev["cx"], s["cy"] - prev["cy"]) <= 0.25 * src_w:
                prev["t1"] = max(prev["t1"], s["t1"])
                prev["hits"] += 1
                continue
            mid = round((prev["t1"] + s["t0"]) / 2.0, 3)
            prev["t1"], s["t0"] = mid, mid
        click_segs.append(s)

    segs = []
    cur_t = 0.0
    for cs in click_segs:
        if cs["t0"] - cur_t >= 0.25:
            pos = _cursor_at(cursor, (cur_t + cs["t0"]) / 2.0) or (init_x, init_y)
            hw, hh = fit_w / (2.0 * base_scale), fit_h / (2.0 * base_scale)
            segs.append({
                "t0": round(cur_t, 3), "t1": round(cs["t0"], 3),
                "cx": round(_clamp(pos[0], hw, src_w - hw), 2),
                "cy": round(_clamp(pos[1], hh, src_h - hh), 2),
                "scale": round(base_scale, 4),
                "box": [round(pos[0]), round(pos[1]), round(pos[0]), round(pos[1])],
                "hits": 1, "hasClick": False,
            })
        segs.append(cs)
        cur_t = cs["t1"]
    if outro_t - cur_t >= 0.25:
        pos = _cursor_at(cursor, (cur_t + outro_t) / 2.0) or (init_x, init_y)
        hw, hh = fit_w / (2.0 * base_scale), fit_h / (2.0 * base_scale)
        segs.append({
            "t0": round(cur_t, 3), "t1": round(outro_t, 3),
            "cx": round(_clamp(pos[0], hw, src_w - hw), 2),
            "cy": round(_clamp(pos[1], hh, src_h - hh), 2),
            "scale": round(base_scale, 4),
            "box": [round(pos[0]), round(pos[1]), round(pos[0]), round(pos[1])],
            "hits": 1, "hasClick": False,
        })
    return segs


def build_segments(points, duration, src_w, src_h, fit_w, fit_h,
                   max_scale: float, cursor=None, mode: str = DEFAULT_MODE) -> list[dict]:
    if not points:
        return []

    # 2. 时空联合聚类：时间相近且屏幕上相近的兴趣点并成一段
    cluster_dist = max(130.0, CLUSTER_DIST_REL * src_w)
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
        has_click = any(p["kind"] == "click" for p in cl)
        box = (min(p["box"][0] for p in cl), min(p["box"][1] for p in cl),
               max(p["box"][2] for p in cl), max(p["box"][3] for p in cl))
        segs.append(_seg_from_box(box, cl[0]["t0"], max(p["t1"] for p in cl),
                                  src_w, src_h, fit_w, fit_h, max_scale,
                                  hits=len(cl), has_click=has_click))

    # 3a. 空间合并：只有真正挨得很近（中心距 ≤ 18% 源宽且视口高重叠）才合并；
    #     倍率门槛锚定目标倍率（防止多轮级联衰减把 1.85× 点击稀释成 1.2× 大框）。
    merge_dist = max(140.0, 0.18 * src_w)
    for _ in range(4):
        changed = False
        out = []
        for s in segs:
            if (out and (s["t0"] - out[-1]["t1"]) * 1000.0 <= MERGE_MAX_GAP_MS
                    and math.hypot(s["cx"] - out[-1]["cx"], s["cy"] - out[-1]["cy"]) <= merge_dist
                    and _overlap_ratio(out[-1], s, fit_w, fit_h) >= MERGE_OVERLAP):
                m = out[-1]
                has_click = bool(m.get("hasClick") or s.get("hasClick"))
                box = (min(m["box"][0], s["box"][0]), min(m["box"][1], s["box"][1]),
                       max(m["box"][2], s["box"][2]), max(m["box"][3], s["box"][3]))
                cand = _seg_from_box(box, m["t0"], max(m["t1"], s["t1"]),
                                     src_w, src_h, fit_w, fit_h, max_scale,
                                     hits=m["hits"] + s["hits"],
                                     has_click=has_click)
                target_ref = min(max_scale, CLICK_TARGET_ZOOM if has_click else DWELL_TARGET_ZOOM)
                min_keep = max(ZOOM_ENTER, target_ref * 0.85)
                if cand["scale"] >= min_keep:
                    out[-1] = cand
                    changed = True
                else:
                    out.append(s)
            else:
                out.append(s)
        segs = out
        if not changed:
            break

    # 3b. 迟滞：倍率太低的段不值得缩放
    segs = [s for s in segs if s["scale"] >= ZOOM_ENTER]

    # 3c. 动态留白与离开检测：点击前提前起势；鼠标明显离开目标区就提前松手，
    #     不再死撑着盯空画面导致鼠标飞出视野。
    leave_px = max(180.0, LEAVE_DIST_REL * src_w)
    for s in segs:
        raw_t0, raw_t1 = s["t0"], s["t1"]
        t0 = max(0.0, raw_t0 - LEAD_S)
        leave_t = _cursor_leave_time(cursor, raw_t1, s["cx"], s["cy"],
                                     leave_px, max_wait=TAIL_DEFAULT_S + 0.5)
        if leave_t is not None:
            # 鼠标在留白窗口内离开：在离开后立刻顺滑收尾
            t1 = min(duration, leave_t + TAIL_AFTER_LEAVE_S)
            # 至少保留一点观看时间，避免眨眼级闪烁
            min_end = min(duration, raw_t0 + MIN_SEG_MS / 1000.0 - LEAD_S * 0.5)
            t1 = max(t1, min(min_end, leave_t + 0.25))
        else:
            t1 = min(duration, raw_t1 + TAIL_DEFAULT_S)
            if (t1 - t0) * 1000.0 < MIN_SEG_MS:
                t1 = min(duration, t0 + MIN_SEG_MS / 1000.0)
        s["t0"] = round(t0, 3)
        s["t1"] = round(max(t0 + 0.25, t1), 3)
        s["cx"] = round(s["cx"], 2)
        s["cy"] = round(s["cy"], 2)
        s["scale"] = round(s["scale"], 4)

    # 3d. 智能间隔桥接：只有两段视野明显重叠、中心挨得近、且间隔很短才桥接；
    #     跨大半屏的两段留出空隙，让相机顺滑拉回全景看清上下文再落焦。
    for a, b in zip(segs, segs[1:]):
        gap = (b["t0"] - a["t1"]) * 1000.0
        dist = math.hypot(b["cx"] - a["cx"], b["cy"] - a["cy"])
        if (0.0 <= gap <= BRIDGE_GAP_MS
                and _overlap_ratio(a, b, fit_w, fit_h) >= BRIDGE_OVERLAP
                and dist <= 0.35 * fit_w):
            a["t1"] = b["t0"]

    # 3e. 段之间不许重叠；若两段挨得很近但相距甚远，留一点呼吸间隙便于过门
    for a, b in zip(segs, segs[1:]):
        if a["t1"] > b["t0"]:
            mid = round((a["t1"] + b["t0"]) / 2.0, 3)
            a["t1"], b["t0"] = mid, mid
    return segs


# --------------------------------------------------------------------------
# 4. 死区跟焦 + 弧线过门 + 双刚度临界阻尼弹簧
# --------------------------------------------------------------------------


def spring_track(segments, duration, out_w, out_h, fit_w=None, fit_h=None,
                 cursor=None, mode: str = DEFAULT_MODE):
    """在 SIM_HZ 上积分，返回 240Hz 的 [(cx, cy, scale, vw, vh)]。

    四维临界阻尼弹簧 `(cx, cy, sx, sy)`（`sx = fit_w / vw, sy = fit_h / vh`）：
      - 全局比例段 `sx == sy == scale`，运动过程中比例严格零漂移；
      - 单段自定义了独立 `vw`/`vh` 时，宽高各自零过冲平滑变形，绝不拉伸画面；
      - 非手动缩放段内开启「舒适死区 + 140ms 预判」跟焦；手动段严格锁定人工构图；
      - 相邻段直接切换且跨越大半屏时，自动在过渡点注入柔和的弧线略退呼吸感。
    """
    fit_w = float(out_w if fit_w is None else fit_w)
    fit_h = float(out_h if fit_h is None else fit_h)
    mode = normalize_mode(mode)
    n = int(duration * SIM_HZ) + 1
    if n <= 0:
        return []

    dt = 1.0 / SIM_HZ
    c_pos = 2.0 * math.sqrt(SPRING_K_POS)
    c_sc = 2.0 * math.sqrt(SPRING_K_SCALE)

    # 预先解析每段的 (tsx, tsy, vw, vh)
    seg_dims = []
    for s in segments:
        vw, vh = seg_viewport(s, fit_w, fit_h, out_w, out_h)
        tsx = fit_w / max(vw, 1.0)
        tsy = fit_h / max(vh, 1.0)
        seg_dims.append((tsx, tsy, vw, vh))

    # 每个 240Hz 步对应的段索引（-1 = 全景）
    seg_idx = [-1] * n
    for si, s in enumerate(segments):
        i0 = max(0, int(s["t0"] * SIM_HZ))
        i1 = min(n, int(s["t1"] * SIM_HZ) + 1)
        for i in range(i0, i1):
            seg_idx[i] = si

    # 预计算相邻段远距直切时的“弧线略退过门”缩放因子（0.68..1.0）
    arc_mul = [1.0] * n
    for si, (a, b) in enumerate(zip(segments, segments[1:])):
        if b["t0"] - a["t1"] <= 0.12:
            dist = math.hypot(b["cx"] - a["cx"], b["cy"] - a["cy"])
            if dist >= ARC_PAN_DIST_REL * fit_w:
                mid_i = int(round(((a["t1"] + b["t0"]) / 2.0) * SIM_HZ))
                half_w_i = int(round(0.22 * SIM_HZ))
                sc_a = math.sqrt(seg_dims[si][0] * seg_dims[si][1])
                sc_b = math.sqrt(seg_dims[si + 1][0] * seg_dims[si + 1][1])
                dip_sc = max(1.15, min(sc_a, sc_b) * 0.68)
                for i in range(max(0, mid_i - half_w_i), min(n, mid_i + half_w_i + 1)):
                    u = abs(i - mid_i) / max(1, half_w_i)
                    blend = 0.5 * (1.0 + math.cos(math.pi * u))
                    base_sc = sc_a if i <= mid_i else sc_b
                    if base_sc > dip_sc:
                        mul = (base_sc - (base_sc - dip_sc) * blend) / base_sc
                        arc_mul[i] = min(arc_mul[i], mul)

    # 构造带死区跟焦的目标轨迹（O(N) 扫描 cursor）
    dz_rel = FOLLOW_DEADZONE_REL if mode == "follow" else DEADZONE_REL
    alpha = 1.0 - math.exp(-dt / CURSOR_SMOOTH_TAU)
    has_cur = bool(cursor)
    ci = 0
    sm_x = cursor[0][1] if has_cur else out_w / 2.0
    sm_y = cursor[0][2] if has_cur else out_h / 2.0

    min_sx = fit_w / float(out_w)
    min_sy = fit_h / float(out_h)

    targets = []
    prev_si = -2
    fx, fy = out_w / 2.0, out_h / 2.0
    for i in range(n):
        t = i * dt
        if has_cur:
            t_look = min(duration, t + LOOKAHEAD_S)
            while ci + 1 < len(cursor) and cursor[ci + 1][0] <= t_look:
                ci += 1
            if ci + 1 < len(cursor):
                t0c, x0c, y0c = cursor[ci]
                t1c, x1c, y1c = cursor[ci + 1]
                k = 0.0 if t1c <= t0c else _clamp((t_look - t0c) / (t1c - t0c), 0.0, 1.0)
                rx, ry = x0c + (x1c - x0c) * k, y0c + (y1c - y0c) * k
            else:
                rx, ry = cursor[ci][1], cursor[ci][2]
            sm_x += (rx - sm_x) * alpha
            sm_y += (ry - sm_y) * alpha

        si = seg_idx[i]
        if si < 0:
            tx, ty, tsx, tsy = out_w / 2.0, out_h / 2.0, MIN_ZOOM, MIN_ZOOM
        else:
            s = segments[si]
            tsx, tsy, _, _ = seg_dims[si]
            if arc_mul[i] < 1.0:
                tsx = max(min_sx, tsx * arc_mul[i])
                tsy = max(min_sy, tsy * arc_mul[i])
            vw_t = _clamp(fit_w / max(tsx, 1e-6), float(MIN_VIEW_PX), float(out_w))
            vh_t = _clamp(fit_h / max(tsy, 1e-6), float(MIN_VIEW_PX), float(out_h))
            if has_cur and not s.get("manual") and max(tsx, tsy) > 1.05:
                if si != prev_si:
                    if prev_si < 0 or mode != "follow":
                        fx, fy = s["cx"], s["cy"]
                dz_x, dz_y = vw_t * dz_rel, vh_t * dz_rel
                if sm_x - fx > dz_x:
                    fx = sm_x - dz_x
                elif sm_x - fx < -dz_x:
                    fx = sm_x + dz_x
                if sm_y - fy > dz_y:
                    fy = sm_y - dz_y
                elif sm_y - fy < -dz_y:
                    fy = sm_y + dz_y
                fx = _clamp(fx, vw_t / 2.0, out_w - vw_t / 2.0)
                fy = _clamp(fy, vh_t / 2.0, out_h - vh_t / 2.0)
                tx, ty = fx, fy
            else:
                tx, ty = s["cx"], s["cy"]
                fx, fy = tx, ty
        prev_si = si
        targets.append((tx, ty, tsx, tsy))

    x = list(targets[0])
    v = [0.0, 0.0, 0.0, 0.0]
    track = []
    for tg in targets:
        for k in (0, 1):
            a = SPRING_K_POS * (tg[k] - x[k]) - c_pos * v[k]
            v[k] += a * dt
            x[k] += v[k] * dt
        for k in (2, 3):
            ak = SPRING_K_SCALE * (tg[k] - x[k]) - c_sc * v[k]
            v[k] += ak * dt
            x[k] += v[k] * dt

        sx = max(x[2], min_sx)
        sy = max(x[3], min_sy)
        vw = _clamp(fit_w / sx, float(MIN_VIEW_PX), float(out_w))
        vh = _clamp(fit_h / sy, float(MIN_VIEW_PX), float(out_h))
        sc = max(MIN_ZOOM, math.sqrt((fit_w / vw) * (fit_h / vh)))
        cx = _clamp(x[0], vw / 2.0, out_w - vw / 2.0)
        cy = _clamp(x[1], vh / 2.0, out_h - vh / 2.0)
        track.append((cx, cy, sc, vw, vh))
    return track


def sample_track(track, duration, fps):
    frames = []
    n = int(duration * fps)
    for i in range(n):
        t = i / fps
        idx = min(len(track) - 1, max(0, int(round(t * SIM_HZ))))
        item = track[idx]
        if len(item) >= 5:
            cx, cy, sc, vw, vh = item
            frames.append([round(t, 4), round(cx, 2), round(cy, 2),
                           round(sc, 4), round(vw, 2), round(vh, 2)])
        else:
            cx, cy, sc = item
            frames.append([round(t, 4), round(cx, 2), round(cy, 2), round(sc, 4)])
    return frames


# --------------------------------------------------------------------------
# 焦点质量指标（selftest 与命令行都打印，改参数前后可直接对比）
# --------------------------------------------------------------------------


def focus_metrics(frames, cursor, dwells, fit_w, fit_h, settle_s: float = 0.30) -> dict:
    """量四件事：停顿帧偏了多少、停顿帧覆盖率、全片鼠标出画率、全景呼吸占比。"""
    if not frames or not cursor:
        return {"err": 0.0, "p90": 0.0, "cover": 1.0, "all_cover": 1.0,
                "full_ratio": 1.0, "swings": 0, "n": 0}

    def nearest(t):
        lo, hi = 0, len(cursor) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if cursor[mid][0] < t:
                lo = mid + 1
            else:
                hi = mid
        return cursor[lo][1], cursor[lo][2]

    errs, inside, n = [], 0, 0
    all_in, full_n = 0, 0
    for fr in frames:
        t = fr[0]
        px, py = nearest(t)
        vw, vh = frame_viewport(fr, fit_w, fit_h)
        in_now = abs(px - fr[1]) <= vw / 2.0 + 1.0 and abs(py - fr[2]) <= vh / 2.0 + 1.0
        if in_now:
            all_in += 1
        if fr[3] <= 1.05:
            full_n += 1
        hit = any(a + settle_s <= t <= b for (a, b) in dwells)
        if not hit:
            continue
        errs.append(math.hypot(px - fr[1], py - fr[2]) / (min(vw, vh) / 2.0))
        if in_now:
            inside += 1
        n += 1
    all_cover = all_in / len(frames)
    full_ratio = full_n / len(frames)
    if not n:
        return {"err": 0.0, "p90": 0.0, "cover": 1.0, "all_cover": all_cover,
                "full_ratio": full_ratio, "swings": _swings(frames), "n": 0}
    errs.sort()
    return {
        "err": statistics.median(errs),
        "p90": errs[int(0.9 * (len(errs) - 1))],
        "cover": inside / n,
        "all_cover": all_cover,
        "full_ratio": full_ratio,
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


def analyze(proj_path: str, fps: int, aspect=None, mode=None, verbose: bool = True):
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
    zmode = resolve_mode(proj, mode)

    cursor, raw_clicks = [], []
    for (t, kind, a, b, c, d) in evs:
        tv = (t - vt0) / 1e6
        if tv < 0 or tv > duration:
            continue
        if kind == KIND_CURSOR:
            cursor.append((tv, a - vs["x"], b - vs["y"]))
        elif kind == KIND_BUTTON and b == 1:  # down
            raw_clicks.append((tv, c - vs["x"], d - vs["y"]))

    clicks = _filter_clicks(raw_clicks, cursor, duration, out_w, out_h)
    ignored = len(raw_clicks) - len(clicks)

    if zmode == "follow":
        points = extract_interest(cursor, clicks, out_w,
                                  dwell_min_ms=SMART_DWELL_MIN_MS,
                                  include_dwells=True, src_h=out_h)
        segs = _build_follow_segments(clicks, cursor, duration, out_w, out_h,
                                      fit_w, fit_h, zmax)
    elif zmode == "clicks":
        points = extract_interest(cursor, clicks, out_w,
                                  include_dwells=False, src_h=out_h)
        segs = build_segments(points, duration, out_w, out_h, fit_w, fit_h, zmax,
                              cursor=cursor, mode=zmode)
    else:  # smart
        points = extract_interest(cursor, clicks, out_w,
                                  dwell_min_ms=SMART_DWELL_MIN_MS,
                                  include_dwells=True, src_h=out_h)
        segs = build_segments(points, duration, out_w, out_h, fit_w, fit_h, zmax,
                              cursor=cursor, mode=zmode)

    track = spring_track(segs, duration, out_w, out_h, fit_w, fit_h,
                         cursor=cursor, mode=zmode)
    frames = sample_track(track, duration, fps)

    dwells = [(p["t0"], p["t1"]) for p in points if p["kind"] == "dwell"]
    metrics = focus_metrics(frames, cursor, dwells, fit_w, fit_h)

    if verbose:
        asp_txt = f"{aw:g}:{ah:g}" if aw and ah else "跟随录制"
        ign_txt = f"（已过滤片头/片尾杂项 {ignored} 次）" if ignored else ""
        print(f"录制 {duration:.2f}s，光标样本 {len(cursor)}，有效点击 {len(clicks)}{ign_txt}，"
              f"模式 {zmode}，取景比例 {asp_txt} → fit {fit_w:.0f}×{fit_h:.0f}"
              f"（倍率上限 自动 {zmax:.2f} / 手动 {max_scale_for(fit_w, fit_h):.2f}）")
        print(f"兴趣点 {len(points)} 个 → 缩放段 {len(segs)} 段")
        for s in segs:
            tag = "点击" if s.get("hasClick") else "停顿"
            print(f"  {s['t0']:6.2f}s → {s['t1']:6.2f}s  [{tag}] "
                  f"scale {s['scale']:.2f}  center ({s['cx']:.0f},{s['cy']:.0f})  "
                  f"hits {s['hits']}")
        sc = [f[3] for f in frames]
        if sc:
            print(f"viewport: scale {min(sc):.2f} ~ {max(sc):.2f}，"
                  f"平均 {sum(sc) / len(sc):.2f}，全景占比 {metrics['full_ratio'] * 100:.0f}%")
        print(f"焦点质量: 全片光标在视口内 {metrics['all_cover'] * 100:.1f}%，"
              f"停顿误差中位 {metrics['err']:.2f} / p90 {metrics['p90']:.2f}，"
              f"倍率反转 {metrics['swings']} 次")

    return {
        "fps": fps, "durationUs": int(duration * 1e6),
        "width": out_w, "height": out_h,
        "aspect": [aw, ah] if aw and ah else [out_w, out_h],
        "mode": zmode,
        "segments": segs, "frames": frames,
    }


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------


def selftest(proj_path: str) -> int:
    """合成 fixture 的场景是已知的：逐条断言段、钳制、过冲与焦点精度。"""
    fps = 60
    r = analyze(proj_path, fps, mode="smart", verbose=True)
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

    for fr in frames:
        t, cx, cy, sc = fr[0], fr[1], fr[2], fr[3]
        w, h = frame_viewport(fr, fit_w, fit_h)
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

    # 焦点精度
    with open(os.path.join(proj_path, "project.json"), encoding="utf-8") as f:
        proj = json.load(f)
    rec = proj["recordings"][0]
    vs = rec["source"]["virtualScreen"]
    evs = read_events(os.path.join(proj_path, "media", rec["id"], "events.bin"))
    vt0 = rec.get("videoT0Us") or rec.get("captureStartUs") or 0
    cursor = [((t - vt0) / 1e6, a - vs["x"], b - vs["y"])
              for (t, kind, a, b, c, d) in evs if kind == KIND_CURSOR]
    cursor = [c for c in cursor if c[0] >= 0]
    dwells = [(p["t0"], p["t1"]) for p in extract_interest(
        cursor, [], r["width"], dwell_min_ms=SMART_DWELL_MIN_MS) if p["kind"] == "dwell"]
    m = focus_metrics(frames, cursor, dwells, fit_w, fit_h)
    if m["n"]:
        if m["err"] > 0.45:
            fails.append(f"焦点误差过大：中位 {m['err']:.2f}（>0.45 视口短边）")
        if m["cover"] < 0.95:
            fails.append(f"光标落在视口内的帧只有 {m['cover'] * 100:.1f}%（<95%）")
    if m["all_cover"] < 0.95:
        fails.append(f"全片光标在视口内的帧只有 {m['all_cover'] * 100:.1f}%（<95%）")

    if fails:
        print("selftest 失败:")
        for f in fails:
            print("  ✗", f)
        return 1
    print(f"selftest 通过 ✓  段数 {len(segs)}，帧数 {len(frames)}，"
          f"scale 峰值 {peak:.2f} / 目标 {tgt:.2f}，焦点误差 {m['err']:.2f}，"
          f"全片覆盖率 {m['all_cover'] * 100:.1f}%")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("proj")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--aspect", default=None,
                    help="取景比例 4:3 / 1:1 / 9:16 …；缺省读 project.json settings.zoom.aspect")
    ap.add_argument("--mode", choices=ZOOM_MODES, default=None,
                    help="跟焦风格：smart（智能点击跟随）/ clicks（仅点击）/ follow（柔和全程跟焦）")
    ap.add_argument("--out", default=None, help="默认写到 <proj>/zoom.json")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        return selftest(a.proj)

    r = analyze(a.proj, a.fps, a.aspect, a.mode)
    out = a.out or os.path.join(a.proj, "zoom.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False)
    print(f"→ {out}  ({len(r['frames'])} 帧)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
