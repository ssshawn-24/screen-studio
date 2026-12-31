#!/usr/bin/env python3
"""render —— 把 .ssproj 渲染成带背景/圆角/阴影/自动缩放/光标的成片。

管线：
    ffmpeg 解码 (VFR -> CFR 60, rgba 管道)
        -> 逐帧：按 zoom.json 取 viewport -> crop + 重采样
        -> 画光标与点击脉冲 -> 圆角 alpha 合成 -> 渐变背景
    -> ffmpeg 编码 (NVENC)
    -> 有音轨时：按各自 t0 锚点 atrim/adelay -> 音量/降噪 -> amix -> AAC

记住三个比例是三件不同的事（详见 README §5）：
    zoom.json.aspect   取景比例，决定每帧裁多大一块（视口 = fit / scale）
    settings.canvas    画布分辨率，只是外框；留空则按取景比例推一个
    fit                以取景比例能塞进源画面的最大矩形，内容区按它排版

性能设计（这里是本文件的核心，不是附注）：
  1. **背景 + 阴影一次性烘焙**：阴影只依赖固定的圆角形状，与内容无关，
     所以背景+阴影合成一次成 uint8 buffer，每帧直接复用，省掉整画布 alpha_composite。
  2. **圆角只在四角 24x24 做 alpha 混合**：圆角之外全是完全不透明像素，直拷即可。
     混合像素从 140 万降到 2304，这一条就砍掉 30ms。
  3. **输出 buffer 复用**：内容区每帧被完整覆盖，区外像素恒定，所以 buffer 只需初始化一次。
     四角混合的背景取样从烘焙图取（只读），不会被上一帧污染。

为什么不用 ffmpeg 滤镜链：圆角的抗锯齿、外阴影、亚像素 viewport 采样，用
geq+alphaextract+overlay 拼出来的观感和可维护性都很差，预览与导出一致性也无法保证。

用法:
    python tools/render.py fixtures/p0-synthetic.ssproj
    python tools/render.py fixtures/p0-synthetic.ssproj --preview 60
    python tools/render.py fixtures/p0-synthetic.ssproj --legacy   # 旧路径，A/B 对比用
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

import audio
import autozoom
import cursorfx
import encoders
import subtitles

FPS = 60
CURSOR_BASE = 44          # 光标的源图基准高度（px），输出时随 scale 等比放大
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# --------------------------------------------------------------------------
# 素材准备（只算一次）
# --------------------------------------------------------------------------


def make_background(w: int, h: int, c_from: str, c_to: str) -> Image.Image:
    """竖直渐变。用 numpy 一次算完，比逐行 draw 快两个数量级。"""
    a = np.array([int(c_from[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
    b = np.array([int(c_to[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    col = a[None, None, :] * (1.0 - t) + b[None, None, :] * t
    arr = np.repeat(col, w, axis=1).astype(np.uint8)
    return Image.fromarray(arr, "RGB")


def make_round_mask(w: int, h: int, radius: int) -> Image.Image:
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    return mask


def make_shadow(mask: Image.Image, margin: int, blur: int, opacity: float) -> Image.Image:
    layer = Image.new("L", (mask.width + 2 * margin, mask.height + 2 * margin), 0)
    layer.paste(mask, (margin, margin))
    layer = layer.filter(ImageFilter.GaussianBlur(blur))
    rgba = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    rgba.putalpha(layer.point(lambda v: int(v * opacity)))
    return rgba


class ComposeCtx:
    """每帧复用的一切：烘焙好的背景+阴影、圆角 mask、输出 buffer、四角索引。"""

    def __init__(self, W, H, cw, ch, ox, oy, radius, bg, shadow, margin, sh_dy, mask):
        self.W, self.H = W, H
        self.cw, self.ch, self.ox, self.oy = cw, ch, ox, oy
        self.r = max(1, min(radius, max(1, cw // 2 - 1), max(1, ch // 2 - 1)))

        baked = bg.copy()
        baked.alpha_composite(shadow, dest=(ox - margin, oy - margin + sh_dy))
        self.bg = np.array(baked.convert("RGB"))           # 只读参照
        self.buf = self.bg.copy()                          # 输出（可复用）
        self.mask = np.array(mask)                         # (ch, cw) uint8
        r = self.r
        self.corners = [
            (0, 0, 0, 0),
            (0, cw - r, 0, cw - r),
            (ch - r, 0, ch - r, 0),
            (ch - r, cw - r, ch - r, cw - r),
        ]


class MotionBlur:
    """内容空间的方向模糊（动态模糊）。

    为什么不是「和上一帧混合」：那是拖影，UI 上的文字会变成双影。真正的
    运动模糊是在一帧内部沿运动方向做多次采样，静态画面完全不受影响。

    强度来自 viewport 的逐帧位移，换算到输出像素：

        shift = -(Δcx, Δcy) * content_w / vw        # 视口右移 = 内容左移

    采样 3 个抽头（当前帧、后 1 份、后 2 份），权重 4:2:1。位移不足半个
    像素时直接返回原数组，不产生任何开销。

    缓冲区全部预分配：1080p 一帧 4.2 MB，每帧重新申请会把内存带宽吃满。
    """

    def __init__(self, w: int, h: int):
        self.acc = np.empty((h, w, 3), np.uint16)
        self.scratch = np.empty((h, w, 3), np.uint8)
        self.out = np.empty((h, w, 3), np.uint8)

    @staticmethod
    def _shifted(dst: np.ndarray, src: np.ndarray, dx: int, dy: int) -> None:
        """dst = src 平移 (dx,dy)，空出来的边用边缘像素重复（否则画布边缘会出现黑边）。"""
        h, w = src.shape[:2]
        yd0, ys0 = max(0, dy), max(0, -dy)
        xd0, xs0 = max(0, dx), max(0, -dx)
        yd1, ys1 = h - max(0, -dy), h - max(0, dy)
        xd1, xs1 = w - max(0, -dx), w - max(0, dx)
        if xd1 <= xd0 or yd1 <= yd0:
            dst[:] = src
            return
        dst[yd0:yd1, xd0:xd1] = src[ys0:ys1, xs0:xs1]
        if xd0 > 0:
            dst[yd0:yd1, :xd0] = dst[yd0:yd1, xd0:xd0 + 1]
        if xd1 < w:
            dst[yd0:yd1, xd1:] = dst[yd0:yd1, xd1 - 1:xd1]
        if yd0 > 0:
            dst[:yd0, :] = dst[yd0:yd0 + 1, :]
        if yd1 < h:
            dst[yd1:, :] = dst[yd1 - 1:yd1, :]

    def apply(self, rgb: np.ndarray, dx: float, dy: float) -> np.ndarray:
        step = max(abs(dx), abs(dy))
        if step < 0.5:
            return rgb
        ix, iy = int(round(dx)), int(round(dy))
        self.acc[:] = rgb
        self.acc *= 4
        for mul, reps in ((1, 2), (2, 1)):
            self._shifted(self.scratch, rgb, ix * mul, iy * mul)
            for _ in range(reps):
                self.acc += self.scratch
        np.floor_divide(self.acc, 7, out=self.acc)
        self.out[:] = self.acc
        return self.out


def compose_fast(ctx: ComposeCtx, content) -> np.ndarray:
    """content: 已画好光标/脉冲的 (cw x ch) RGB（PIL 图或 numpy 视图）。"""
    rgb = content if isinstance(content, np.ndarray) else np.asarray(content)
    r, cw, ch, ox, oy = ctx.r, ctx.cw, ctx.ch, ctx.ox, ctx.oy
    out = ctx.buf

    # 不透明区直拷：中间整条 + 上下两条的中间段
    out[oy + r:oy + ch - r, ox:ox + cw] = rgb[r:ch - r]
    out[oy:oy + r, ox + r:ox + cw - r] = rgb[:r, r:cw - r]
    out[oy + ch - r:oy + ch, ox + r:ox + cw - r] = rgb[ch - r:, r:cw - r]

    # 只有四角需要 alpha 混合；背景取样从烘焙图取，保证 buffer 复用安全
    m = ctx.mask
    for (sy, sx, dy, dx) in ctx.corners:
        a = m[sy:sy + r, sx:sx + r].astype(np.uint16)[:, :, None]
        src = rgb[sy:sy + r, sx:sx + r].astype(np.uint16)
        dst = ctx.bg[oy + dy:oy + dy + r, ox + dx:ox + dx + r].astype(np.uint16)
        out[oy + dy:oy + dy + r, ox + dx:ox + dx + r] = (
            (src * a + dst * (255 - a) + 127) // 255).astype(np.uint8)
    return out


# --------------------------------------------------------------------------
# 旧路径（整画布 alpha_composite），保留做 A/B 对比
# --------------------------------------------------------------------------


def compose_legacy(src, zf, mask, cw, ch, ox, oy, bg, shadow, margin, sh_dy,
                   cur=None, pulses=(), fit=(None, None)):
    cx, cy, scale = zf[1], zf[2], zf[3]
    sw, sh = src.size
    fit_w = sw if fit[0] is None else fit[0]
    fit_h = sh if fit[1] is None else fit[1]
    vw, vh = autozoom.frame_viewport(zf, fit_w, fit_h)
    cx = min(max(cx, vw / 2.0), sw - vw / 2.0)
    cy = min(max(cy, vh / 2.0), sh - vh / 2.0)
    box = (cx - vw / 2.0, cy - vh / 2.0, cx + vw / 2.0, cy + vh / 2.0)
    resample = Image.BICUBIC if scale > 1.2 else Image.LANCZOS
    content = src.crop(tuple(int(round(v)) for v in box)).resize((cw, ch), resample).convert("RGBA")
    k_out = cw / vw
    if cur is not None and cur[2]:
        rx = (cur[0] - box[0]) / vw
        ry = (cur[1] - box[1]) / vh
        if 0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0:
            cb = cursorfx.make_cursor(int(CURSOR_BASE * k_out))
            content.paste(cb, (int(rx * cw), int(ry * ch)), cb)
    for (px, py, k) in pulses:
        rx = (px - box[0]) / vw
        ry = (py - box[1]) / vh
        if -0.15 <= rx <= 1.15 and -0.15 <= ry <= 1.15:
            rr = (10.0 + 34.0 * k) * k_out
            alpha = int(215 * (1.0 - k) ** 1.4)
            layer = Image.new("RGBA", content.size, (0, 0, 0, 0))
            ImageDraw.Draw(layer).ellipse(
                [rx * cw - rr, ry * ch - rr, rx * cw + rr, ry * ch + rr],
                outline=(255, 255, 255, alpha), width=max(2, int((2 + 3 * k) * k_out)))
            content.alpha_composite(layer)
    content.putalpha(mask)
    canvas = bg.copy()
    canvas.alpha_composite(shadow, dest=(ox - margin, oy - margin + sh_dy))
    canvas.alpha_composite(content, dest=(ox, oy))
    return canvas


# --------------------------------------------------------------------------
# viewport 裁剪 + 光标绘制（两条路径共用）
# --------------------------------------------------------------------------


def render_content(src: Image.Image, zf, cw: int, ch: int, cur, pulses,
                   fit=(None, None), cursor_base: int = CURSOR_BASE) -> tuple:
    """返回 (RGB content_image, box)。用 RGB 而非 RGBA：解码省 25% 管道带宽，
    且圆角靠四角混合完成，不需要整图 alpha 通道。

    支持逐帧自定义视口宽高 (vw, vh)：画面按原比例裁剪并无拉伸缩放进 (cw, ch)。
    """
    cx, cy = zf[1], zf[2]
    sw, sh = src.size
    fit_w = sw if fit[0] is None else fit[0]
    fit_h = sh if fit[1] is None else fit[1]
    vw, vh = autozoom.frame_viewport(zf, fit_w, fit_h)
    cx = min(max(cx, vw / 2.0), sw - vw / 2.0)
    cy = min(max(cy, vh / 2.0), sh - vh / 2.0)
    box = (cx - vw / 2.0, cy - vh / 2.0, cx + vw / 2.0, cy + vh / 2.0)
    content = src.crop(tuple(int(round(v)) for v in box)).resize((cw, ch), Image.BILINEAR)

    k_out = cw / vw
    if cur is not None and cur[2]:
        rx = (cur[0] - box[0]) / vw
        ry = (cur[1] - box[1]) / vh
        if 0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0:
            cb = cursorfx.make_cursor(int(cursor_base * k_out))
            content.paste(cb, (int(rx * cw), int(ry * ch)), cb)
    for (px, py, k) in pulses:
        rx = (px - box[0]) / vw
        ry = (py - box[1]) / vh
        if -0.15 <= rx <= 1.15 and -0.15 <= ry <= 1.15:
            rr = (10.0 + 34.0 * k) * k_out
            alpha = int(215 * (1.0 - k) ** 1.4)
            ccx, ccy = rx * cw, ry * ch
            x0, y0 = int(ccx - rr) - 2, int(ccy - rr) - 2
            x1, y1 = int(ccx + rr) + 3, int(ccy + rr) + 3
            # 只在圆环 bbox 内建小图层，避免每帧分配整画布 RGBA
            w, h = max(1, x1 - x0), max(1, y1 - y0)
            layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            ImageDraw.Draw(layer).ellipse(
                [-x0 + ccx - rr, -y0 + ccy - rr, -x0 + ccx + rr, -y0 + ccy + rr],
                outline=(255, 255, 255, alpha), width=max(2, int((2 + 3 * k) * k_out)))
            content.paste(layer, (x0, y0), layer)
    return content, box


# --------------------------------------------------------------------------


def run_parallel(a, total: int, out: str, enc_name: str = "hevc_nvenc") -> int:
    """把时间轴切成 N 段，各起一个独立进程渲染，最后无损拼接。

    为什么是进程而不是线程：实测 12 核机器上 4 线程只有 45ms（不如单线程 42ms），
    PIL 的 resize 不释放 GIL，线程并行拿不到任何东西。进程级并行才能真正吃满多核。
    """
    import math
    import shutil
    import tempfile

    jobs = max(1, a.jobs)
    # 临时目录必须落在 workspace 内：系统 Temp 在沙箱下不可写。
    # 并且**不能用 tempfile.mkdtemp** —— 它用 mode 0700 建目录，在 Windows 上会把
    # 继承的 ACL 摘掉，于是子进程里的 ffmpeg 打开输出文件报 "Permission denied"。
    # os.makedirs 默认继承父目录 ACL，子进程才写得进去。
    import uuid
    segroot = os.path.join(os.path.dirname(os.path.abspath(out)), ".ssr_segments")
    os.makedirs(segroot, exist_ok=True)
    tmpdir = os.path.join(segroot, "seg_" + uuid.uuid4().hex[:8])
    os.makedirs(tmpdir, exist_ok=True)
    chunk = math.ceil(total / jobs)
    segs, procs = [], []
    print(f"分段并行: {jobs} 段 × 约 {chunk} 帧，共 {total} 帧")
    try:
        for j in range(jobs):
            s = j * chunk
            n = min(chunk, total - s)
            if n <= 0:
                break
            p = os.path.join(tmpdir, f"part{j:02d}.mp4")
            prefix = ([sys.executable, "--run", os.path.abspath(__file__)]
                      if getattr(sys, "frozen", False)
                      else [sys.executable, os.path.abspath(__file__)])
            cmd = prefix + [a.proj,
                   "--start", str(s), "--preview", str(n), "--threads", "1",
                   "--qp", str(a.qp), "--out", p]
            if a.canvas:
                cmd += ["--canvas", a.canvas]
            if a.padding is not None:
                cmd += ["--padding", str(a.padding)]
            if a.radius is not None:
                cmd += ["--radius", str(a.radius)]
            if a.bg_from:
                cmd += ["--bg-from", a.bg_from]
            if a.bg_to:
                cmd += ["--bg-to", a.bg_to]
            if a.no_cursor:
                cmd += ["--no-cursor"]
            if enc_name != "hevc_nvenc":
                cmd += ["--encoder", enc_name]
            if a.ffmpeg != "ffmpeg":
                cmd += ["--ffmpeg", a.ffmpeg]
            procs.append((j, p, subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                                 stderr=subprocess.PIPE,
                                                 creationflags=_NO_WINDOW)))
            segs.append(p)
            print(f"  段 {j}: 帧 {s}..{s + n}  -> {os.path.basename(p)}", flush=True)

        fail = 0
        for j, p, pr in procs:
            err = pr.stderr.read().decode("utf-8", "replace")
            if pr.wait() != 0:
                print(f"  段 {j} 失败 (rc={pr.returncode}):\n{err.strip()[-600:]}",
                      file=sys.stderr)
                fail += 1
        if fail:
            return 1

        listfile = os.path.join(tmpdir, "list.txt")
        with open(listfile, "w", encoding="utf-8") as f:
            for p in segs:
                f.write("file '" + p.replace("\\", "/") + "'\n")
        cc = subprocess.run([a.ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0",
                             "-i", listfile, "-c", "copy", out], capture_output=True,
                            creationflags=_NO_WINDOW)
        if cc.returncode != 0:
            print("拼接失败: " + cc.stderr.decode("utf-8", "replace")[:300], file=sys.stderr)
            return 1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        try:
            os.rmdir(segroot)
        except OSError:
            pass

    size = os.path.getsize(out) if os.path.exists(out) else 0
    print(f"完成 → {out}  ({size/1048576:.2f} MiB, {jobs} 段并行)")
    return 0


# --------------------------------------------------------------------------


def motion_blur_cfg(settings: dict) -> tuple[bool, float]:
    """settings.motionBlur 既接受布尔（P3 占位就是这么写的），也接受 {enabled,strength}。"""
    mb = settings.get("motionBlur", False)
    if isinstance(mb, dict):
        try:
            strength = float(mb.get("strength", 0.5))
        except (TypeError, ValueError):
            strength = 0.5
        return bool(mb.get("enabled", False)), max(0.0, min(1.0, strength))
    return bool(mb), 0.5


def cursor_cfg(settings: dict) -> dict:
    c = settings.get("cursor") or {}
    if not isinstance(c, dict):
        c = {}
    try:
        size = max(0.5, min(2.0, float(c.get("size", 1.0))))
    except (TypeError, ValueError):
        size = 1.0
    return {
        "visible": bool(c.get("visible", True)),
        "size": size,
        "smooth": bool(c.get("smooth", True)),
        "clickPulse": bool(c.get("clickPulse", True)),
    }


def trim_range(settings: dict, total_frames: int) -> tuple[int, int]:
    """settings.trim = {start, end}（秒）-> (start_frame, end_frame)。"""
    tr = settings.get("trim") or {}
    if not isinstance(tr, dict) or total_frames <= 0:
        return 0, total_frames
    try:
        s_sec = max(0.0, float(tr.get("start") or 0.0))
    except (TypeError, ValueError):
        s_sec = 0.0
    try:
        e_sec = float(tr.get("end") or 0.0)
    except (TypeError, ValueError):
        e_sec = 0.0
    sf = max(0, min(total_frames - 1, int(round(s_sec * FPS))))
    ef = total_frames if e_sec <= 0 else max(sf + 1, min(total_frames, int(round(e_sec * FPS))))
    return sf, ef


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("proj")
    ap.add_argument("--canvas", default=None,
                    help="输出画布 WxH，默认按取景比例推（短边沿用录制短边）")
    ap.add_argument("--padding", type=int, default=None)
    ap.add_argument("--radius", type=int, default=None)
    ap.add_argument("--bg-from", default=None)
    ap.add_argument("--bg-to", default=None)
    ap.add_argument("--preview", type=int, default=0, help="只渲染前 N 帧")
    ap.add_argument("--start", type=int, default=0, help="起始帧（分段并行时由主进程传入）")
    ap.add_argument("--jobs", type=int, default=1,
                    help="分段并行进程数：每段独立解码/合成/编码后拼接")
    ap.add_argument("--no-cursor", action="store_true", help="不重绘光标，用于 A/B 对比")
    ap.add_argument("--no-subtitles", action="store_true", help="不烧字幕")
    ap.add_argument("--subtitles", default=None,
                    help="字幕文件路径，默认 <proj>/subtitles.json")
    ap.add_argument("--no-audio", action="store_true", help="忽略音轨，只出画面")
    ap.add_argument("--legacy", action="store_true", help="旧合成路径，A/B 对比用")
    ap.add_argument("--threads", type=int, default=0,
                    help="合成线程数，0 = min(4, cpu)。线程受 GIL 限制，通常不如 --jobs")
    ap.add_argument("--out", default=None)
    ap.add_argument("--encoder", default="auto",
                    help="auto = 启动时探测（NVIDIA→hevc_nvenc, AMD→hevc_amf, 无硬编→libx265）")
    ap.add_argument("--qp", type=int, default=20)
    ap.add_argument("--pipeline", choices=("auto", "cpu", "gpu"), default="auto",
                    help="auto = 画布 >4MP 且本机支持时走 GPU（4K 快 ~5 倍，背景为纯色）")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    a = ap.parse_args()

    with open(os.path.join(a.proj, "project.json"), encoding="utf-8") as f:
        proj = json.load(f)
    rec = proj["recordings"][0]
    settings = proj.get("settings", {})
    media = os.path.join(a.proj, "media", rec["id"])

    zoom_path = os.path.join(a.proj, "zoom.json")
    if not os.path.exists(zoom_path):
        print(f"缺 {zoom_path}，先跑 tools/autozoom.py", file=sys.stderr)
        return 2
    with open(zoom_path, encoding="utf-8") as f:
        zoom = json.load(f)

    vs = rec["source"]["virtualScreen"]
    src_w, src_h = vs["w"], vs["h"]

    # 取景比例：zoom.json 是自描述的（autozoom / 编辑器都会写），缺省跟随录制分辨率。
    # 它只决定"每帧裁多大一块"，与画布完全解耦：画布可以横屏，取景可以竖屏。
    aw, ah = autozoom.parse_aspect(zoom.get("aspect"))
    if not aw or not ah:
        aw, ah = float(src_w), float(src_h)
    fit_w, fit_h = autozoom.fit_size(src_w, src_h, aw, ah)

    # 画布：命令行 > project.json settings.canvas > 按取景比例推出的默认值
    # （界面把"输出画布"也写进了 settings，这样刷新页面不会丢）
    canvas = a.canvas or settings.get("canvas") or ""
    if canvas:
        cw0, ch0 = (int(v) for v in canvas.lower().split("x"))
    else:
        cw0, ch0 = autozoom.canvas_size(src_w, src_h, fit_w, fit_h)
    a.canvas = canvas or None          # 分段并行的子进程要拿到同一个值
    pad = a.padding if a.padding is not None else settings.get("padding", 96)
    radius = a.radius if a.radius is not None else settings.get("radius", 24)
    bgc = settings.get("background", {})
    bg_from = a.bg_from or bgc.get("from", "#1a1a2e")
    bg_to = a.bg_to or bgc.get("to", "#0f3460")

    # 内容区跟**取景比例**排版（不是画布比例）：画布 1920×1080 + 取景 4:3 时
    # 内容区就是 4:3（1440×1080），左右露背景。取景 = 源比例时与旧版一致。
    content_w, content_h, ox, oy = autozoom.content_rect(cw0, ch0, fit_w / fit_h, pad)

    frames = zoom["frames"]
    video = os.path.join(media, "video.mkv")
    out = a.out or os.path.join(a.proj, "render.mp4")

    # 音频轨：录制端每条轨一个文件 + 自己的 t0 锚点（见 tools/audio.py）。
    # 混音在导出端做，改音量/静音/降噪只需要重出，不损失原始录音。
    audio_tracks: list[dict] = []
    if not a.no_audio:
        audio_tracks = [t for t in ((rec.get("audio") or {}).get("tracks") or [])
                        if t.get("file")]
    audio_cfg = settings.get("audio") or {}

    enc_name = a.encoder
    if enc_name == "auto":
        enc_name = encoders.select(ffmpeg=a.ffmpeg, mode="render")

    # 裁剪范围：命令行 --start/--preview 优先；否则遵循 project.json settings.trim
    total = len(frames)
    if a.start == 0 and a.preview == 0:
        trim_s, trim_e = trim_range(settings, total)
        start = trim_s
        limit = max(0, trim_e - trim_s)
        is_trimmed = (trim_s > 0 or trim_e < total)
    else:
        start = max(0, min(a.start, max(0, total - 1)))
        limit = a.preview if a.preview > 0 else total - start
        limit = max(0, min(limit, total - start))
        is_trimmed = False

    # 只有「从头渲染整片且未裁剪」才走分段并行；带 --start/--preview 的是子任务本身
    if a.jobs > 1 and a.start == 0 and a.preview == 0 and not a.legacy and not is_trimmed:
        if audio_tracks:
            # 每段都要重算 atrim/adelay，且 README 已实测并行在这台机器上无收益
            print("音频: 分段并行需要按段重算音频裁剪，且并行实测无收益，降级为单进程")
        elif cw0 * ch0 > 4_000_000:
            # 实测：4K 每路要 ~300MB（4K raw 管道 + PIL 缓冲），2 路并发即
            # "Cannot allocate memory"。4K 一律单进程，反正并行也没有吞吐收益。
            print("分段并行: 4K 输出单路约 300MB，2 路并发实测 OOM，降级为单进程")
        else:
            return run_parallel(a, len(frames), out, enc_name)

    cur_cfg = cursor_cfg(settings)
    cursor_base = max(12, int(round(CURSOR_BASE * cur_cfg["size"])))
    track, clicks = [], []
    if not a.no_cursor and cur_cfg["visible"]:
        events = os.path.join(media, "events.bin")
        if os.path.exists(events):
            vt0 = rec.get("videoT0Us") or rec.get("captureStartUs") or 0
            dur = zoom["durationUs"] / 1e6
            track, clicks = cursorfx.load_track(
                events, vt0, dur, FPS, (vs["x"], vs["y"]), src_w, src_h)
            if cur_cfg["smooth"] and track:
                track = cursorfx.smooth_track(track, fps=FPS)
            if not cur_cfg["clickPulse"]:
                clicks = []
            vis = sum(1 for c in track if c and c[2])
            print(f"光标: {len(track)} 帧轨迹，{vis} 帧可见，点击 {len(clicks)} 次"
                  f"（大小 {int(round(cur_cfg['size'] * 100))}%{'，平滑' if cur_cfg['smooth'] else ''}）")
    elif not cur_cfg["visible"]:
        print("光标: 已在设置中隐藏")

    mb_on, mb_strength = motion_blur_cfg(settings)

    # GPU 管线：4K 的主力路径。libplacebo 不做渐变背景/阴影/点击脉冲，
    # 所以只在画布大（>4MP，CPU 路径已经慢到不可用）时才自动选它。
    want_gpu = a.pipeline == "gpu" or (a.pipeline == "auto" and cw0 * ch0 > 4_000_000)
    if want_gpu and not a.legacy:
        import gpu_render                     # 延迟导入：gpu_render 反过来依赖本模块的常量
        ok, why = gpu_render.probe_support(a.ffmpeg, enc_name)
        if ok:
            dec_label = gpu_render.decode_candidates(a.ffmpeg, enc_name)[0]
            if mb_on:
                print("动态模糊: GPU 管线未实现（需要 --pipeline cpu）")
            print(f"管线: gpu（{dec_label} 解码 + libplacebo 合成 + {enc_name}，"
                  f"背景为纯色 {bg_from}，无渐变/阴影/点击脉冲）")
            rc = gpu_render.render({
                "proj": a.proj, "out": out, "ffmpeg": a.ffmpeg, "video": video,
                "enc_name": enc_name, "qp": a.qp, "frames": frames, "track": track,
                "cursor_size": cur_cfg["size"],
                "start": start, "preview": limit, "bg_from": bg_from,
                "radius": radius, "audio_tracks": audio_tracks, "audio_cfg": audio_cfg,
                "video_t0_us": rec.get("videoT0Us") or rec.get("captureStartUs") or 0,
                "geo": {"src_w": src_w, "src_h": src_h, "cw": cw0, "ch": ch0,
                        "content_w": content_w, "content_h": content_h,
                        "fit_w": fit_w, "fit_h": fit_h, "pad": pad,
                        "ox": ox, "oy": oy},
            })
            if rc != 2:
                return rc
            print("GPU 管线首块就失败，回退 CPU 合成")
        else:
            if a.pipeline == "gpu":
                print(f"--pipeline gpu 不可用: {why}", file=sys.stderr)
                return 2
            print(f"GPU 不可用（{why}），4K 走 CPU 合成（约慢 5 倍）")

    # 素材只算一次。放在并行分支之后：分段并行时父进程不合成，没必要为 4K
    # 先烘一张 33MB 的背景+阴影。ctx 由各工作线程各自持有（见 get_ctx），
    # 这里再建一份只会白占 ~100MB（4K 时）。
    bg = make_background(cw0, ch0, bg_from, bg_to).convert("RGBA")
    mask = make_round_mask(content_w, content_h, radius)
    margin = 64
    shadow = make_shadow(mask, margin, max(12, radius * 2), 0.45)
    sh_dy = 24

    # 分段渲染或裁剪起点用 -ss 定位；accurate_seek 默认开启，按帧边界对齐
    dec_cmd = [a.ffmpeg, "-v", "error"]
    if start > 0:
        dec_cmd += ["-ss", f"{start / FPS:.6f}"]
    dec_cmd += ["-i", video, "-vf", f"fps={FPS}", "-f", "rawvideo",
                "-pix_fmt", "rgb24", "-"]
    dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           bufsize=content_w * 4 * 4, creationflags=_NO_WINDOW)

    frame_bytes = src_w * src_h * 3
    written = 0

    # 音频：视频 rawvideo 固定是输入 0，音轨从输入 1 开始；两个 filter 图不能混用
    # -vf，所以有音频时把 format=yuv420p 也搬进 filter_complex。
    seg_start_s = start / FPS
    seg_dur_s = limit / FPS
    a_inputs, a_filter, a_count = audio.build_mix(
        audio_tracks, a.proj, rec.get("videoT0Us") or rec.get("captureStartUs") or 0,
        seg_start_s, seg_dur_s, audio_cfg)

    enc_cmd = [a.ffmpeg, "-y", "-v", "error",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{cw0}x{ch0}", "-r", str(FPS),
               "-i", "-"]
    enc_cmd += a_inputs          # 所有输入必须在 encoder 参数之前：ffmpeg 的选项是位置相关的
    enc_cmd += encoders.encoder_args(enc_name, qp=a.qp, mode="render")
    if a_count:
        enc_cmd += ["-filter_complex", f"[0:v]format=yuv420p[vout];{a_filter}",
                    "-map", "[vout]", "-map", "[aout]",
                    "-c:a", "aac", "-b:a", audio.AAC_BITRATE,
                    "-ar", str(audio.SAMPLE_RATE), "-ac", str(audio.CHANNELS)]
    else:
        enc_cmd += ["-vf", "format=yuv420p"]
    enc_cmd += ["-g", "120", "-movflags", "+faststart", out]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                           bufsize=content_w * 4 * 4, creationflags=_NO_WINDOW)

    n_workers = a.threads if a.threads > 0 else min(4, os.cpu_count() or 2)
    print(f"渲染: {src_w}x{src_h} -> {cw0}x{ch0}  "
          f"取景 {aw:g}:{ah:g}（fit {fit_w:.0f}x{fit_h:.0f}）"
          f"  内容 {content_w}x{content_h}  "
          f"pad {pad}  radius {radius}  帧 {start}..{start + limit}  "
          f"路径 {'legacy' if a.legacy else 'fast'}  合成线程 {n_workers}"
          f"{'  动态模糊 %.2f' % mb_strength if mb_on else ''}")
    if a_count:
        print(f"音频: {a_count} 轨混入 {audio.summary(audio_tracks)} → AAC {audio.AAC_BITRATE}")
    elif audio_tracks:
        print("音频: 音轨被静音或文件缺失，本次只出画面")

    # 每个工作线程独占 ComposeCtx 缓存：常态命中默认单份（零开销），
    # 遇到自定义比例段变形时按 (fcw, fch, fox, foy) 复用并快速缩放阴影，不重跑高斯模糊。
    tls = threading.local()

    def get_ctx(fcw: int = content_w, fch: int = content_h,
                fox: int = ox, foy: int = oy):
        key = (fcw, fch, fox, foy)
        cache = getattr(tls, "ctx_cache", None)
        if cache is None:
            cache = {}
            tls.ctx_cache = cache
        c = cache.get(key)
        if c is None:
            if key == (content_w, content_h, ox, oy):
                c = ComposeCtx(cw0, ch0, fcw, fch, fox, foy, radius,
                               bg, shadow, margin, sh_dy, mask)
            else:
                rad = min(radius, max(1, fcw // 2 - 1), max(1, fch // 2 - 1))
                m2 = make_round_mask(fcw, fch, rad)
                sh2 = shadow.resize((fcw + 2 * margin, fch + 2 * margin), Image.BILINEAR)
                c = ComposeCtx(cw0, ch0, fcw, fch, fox, foy, rad,
                               bg, sh2, margin, sh_dy, m2)
            if len(cache) >= 16:
                # 保留默认 key，淘汰最早的变形过渡帧缓存
                for old_k in list(cache.keys()):
                    if old_k != (content_w, content_h, ox, oy):
                        del cache[old_k]
                        break
            cache[key] = c
        return c

    tls_mb = threading.local()

    def get_mb(fcw: int = content_w, fch: int = content_h):
        mb_map = getattr(tls_mb, "mb_map", None)
        if mb_map is None:
            mb_map = {}
            tls_mb.mb_map = mb_map
        c = mb_map.get((fcw, fch))
        if c is None:
            if len(mb_map) >= 6:
                mb_map.clear()
            c = MotionBlur(fcw, fch)
            mb_map[(fcw, fch)] = c
        return c

    def mb_step(i, fcw: int = content_w):
        """一帧的模糊位移（输出像素）。视口右移 → 内容左移，所以取负号。

        快门按 0.5 帧算，3 抽头摊开成 2 步，所以单步再除以 2。
        上限 12 px：硬切镜头/瞬移会让位移爆掉，糊成一片反而更假。
        """
        if i <= 0:
            return 0.0, 0.0
        f1 = frames[min(i, len(frames) - 1)]
        f0 = frames[max(0, i - 1)]
        vw1, _vh1 = autozoom.frame_viewport(f1, fit_w, fit_h)
        k = fcw / max(vw1, 1.0) * 0.25 * mb_strength
        dx, dy = -(f1[1] - f0[1]) * k, -(f1[2] - f0[2]) * k
        step = max(abs(dx), abs(dy))
        if step > 12.0:
            s = 12.0 / step
            dx, dy = dx * s, dy * s
        return dx, dy

    # --- 字幕：画在内容区图层上（随圆角裁剪），预览与导出同一份代码 ---
    _sub_doc = None
    _sub_cache: dict[tuple[int, int], "subtitles.Renderer"] = {}
    _sub_lock = threading.Lock()
    if not a.no_subtitles:
        _sp = a.subtitles or os.path.join(a.proj, "subtitles.json")
        if os.path.exists(_sp):
            _sub_doc = subtitles.load(_sp)
            if _sub_doc["cues"]:
                print(f"字幕: {len(_sub_doc['cues'])} 条（{os.path.basename(_sp)}）")
            else:
                _sub_doc = None

    def _sub_for(fcw: int, fch: int):
        """按内容区尺寸缓存 Renderer（aspect 逐帧变化时会有多份）。"""
        if _sub_doc is None:
            return None
        key = (fcw, fch)
        with _sub_lock:
            r = _sub_cache.get(key)
            if r is None:
                r = subtitles.Renderer(_sub_doc, fcw, fch)
                _sub_cache[key] = r
            return r

    def work_fast(i, buf):
        src = Image.fromarray(np.frombuffer(buf, np.uint8).reshape(src_h, src_w, 3), "RGB")
        zf = frames[min(i, len(frames) - 1)]
        vw, vh = autozoom.frame_viewport(zf, fit_w, fit_h)
        if abs(vw / max(vh, 1.0) - fit_w / max(fit_h, 1.0)) > 1e-3:
            fcw, fch, fox, foy = autozoom.content_rect(cw0, ch0, vw / max(vh, 1.0), pad)
        else:
            fcw, fch, fox, foy = content_w, content_h, ox, oy
        cur = track[i] if i < len(track) else (track[-1] if track else None)
        pulses = cursorfx.click_pulse(clicks, i / FPS) if clicks else ()
        content, _box = render_content(src, zf, fcw, fch, cur, pulses,
                                       (fit_w, fit_h), cursor_base=cursor_base)
        _sr = _sub_for(fcw, fch)
        if _sr is not None:
            # 字幕画在动态模糊之前：文字本身不该被抹开
            _sr.draw(content, i / FPS)
        if mb_on:
            content = get_mb(fcw, fch).apply(np.asarray(content), *mb_step(i, fcw))
        return compose_fast(get_ctx(fcw, fch, fox, foy), content).tobytes()

    def work_legacy(i, buf):
        src = Image.fromarray(np.frombuffer(buf, np.uint8).reshape(src_h, src_w, 3), "RGB")
        zf = frames[min(i, len(frames) - 1)]
        cur = track[i] if i < len(track) else (track[-1] if track else None)
        pulses = cursorfx.click_pulse(clicks, i / FPS) if clicks else ()
        canvas = compose_legacy(src, zf, mask, content_w, content_h, ox, oy,
                                bg, shadow, margin, sh_dy, cur=cur, pulses=pulses,
                                fit=(fit_w, fit_h))
        return canvas.convert("RGB").tobytes()

    work = work_legacy if a.legacy else work_fast

    def finish():
        try:
            enc.stdin.close()
        except Exception:
            pass
        try:
            dec.stdout.close()
        except Exception:
            pass
        dec.wait()
        err = enc.stderr.read().decode("utf-8", "replace").strip()
        enc.wait()
        if err:
            print("ffmpeg: " + err.splitlines()[-1], file=sys.stderr)

    if n_workers <= 1:
        # 单线程直接循环：无线程/队列开销。实测线程受 GIL 限制（PIL resize 不释放），
        # 4 线程只有 45ms，还不如这份 42ms，所以 1 就是最优的单段参数。
        try:
            for k in range(limit):
                buf = dec.stdout.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                enc.stdin.write(work(start + k, buf))
                written += 1
                if written % 60 == 0:
                    print(f"  {written}/{limit}  frames", flush=True)
        finally:
            finish()
    else:
        # 三级流水线：读解码 -> 线程池合成 -> 写编码。
        q_in: queue.Queue = queue.Queue(maxsize=max(2, n_workers))
        q_out: queue.Queue = queue.Queue(maxsize=max(2, n_workers))
        reader_stop = threading.Event()

        def reader():
            try:
                while not reader_stop.is_set():
                    buf = dec.stdout.read(frame_bytes)
                    if len(buf) < frame_bytes:
                        break
                    q_in.put(buf)
            finally:
                q_in.put(None)

        def writer():
            while True:
                item = q_out.get()
                if item is None:
                    break
                try:
                    enc.stdin.write(item)
                except Exception:
                    break

        rt = threading.Thread(target=reader, name="decode", daemon=True)
        wt = threading.Thread(target=writer, name="encode", daemon=True)
        pool = ThreadPoolExecutor(max_workers=max(1, n_workers))

        try:
            rt.start()
            wt.start()
            pending = []
            submitted = 0
            eof = False
            while True:
                if not eof:
                    buf = q_in.get()
                    if buf is None:
                        eof = True
                    elif submitted < limit:
                        pending.append(pool.submit(work, start + submitted, buf))
                        submitted += 1
                    # submitted 达到 limit 后仍要把 q_in 读空，否则 reader 会堵住

                while pending and (len(pending) >= n_workers * 2 or eof):
                    fut = pending.pop(0)
                    q_out.put(fut.result())
                    written += 1
                    if written % 60 == 0:
                        print(f"  {written}/{limit}  frames", flush=True)

                if eof and not pending:
                    break
                if submitted >= limit and not pending:
                    break
        finally:
            reader_stop.set()
            pool.shutdown(wait=False)
            try:
                q_out.put(None)
            except Exception:
                pass
            finish()

    if written == 0:
        print("失败：没有写出任何帧", file=sys.stderr)
        return 1
    size = os.path.getsize(out) if os.path.exists(out) else 0
    print(f"完成 → {out}  ({written} 帧, {size/1048576:.2f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
