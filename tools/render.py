#!/usr/bin/env python3
"""render —— 把 .ssproj 渲染成带背景/圆角/阴影/自动缩放/光标的成片。

管线：
    ffmpeg 解码 (VFR -> CFR 60, rgba 管道)
        -> 逐帧：按 zoom.json 取 viewport -> crop + 重采样
        -> 画光标与点击脉冲 -> 圆角 alpha 合成 -> 渐变背景
    -> ffmpeg 编码 (NVENC)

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
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

import cursorfx

FPS = 60
CURSOR_BASE = 44          # 光标的源图基准高度（px），输出时随 scale 等比放大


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
        self.r = max(1, radius)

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


def compose_fast(ctx: ComposeCtx, content: Image.Image) -> np.ndarray:
    """content: 已画好光标/脉冲的 (cw x ch) RGB。返回复用后的输出 buffer。"""
    rgb = np.asarray(content)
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
                   cur=None, pulses=()):
    _t, cx, cy, scale = zf
    sw, sh = src.size
    vw = sw / scale
    vh = sh / scale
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


def render_content(src: Image.Image, zf, cw: int, ch: int, cur, pulses) -> tuple:
    """返回 (RGB content_image, box)。用 RGB 而非 RGBA：解码省 25% 管道带宽，
    且圆角靠四角混合完成，不需要整图 alpha 通道。"""
    _t, cx, cy, scale = zf
    sw, sh = src.size
    vw = sw / scale
    vh = sh / scale
    cx = min(max(cx, vw / 2.0), sw - vw / 2.0)
    cy = min(max(cy, vh / 2.0), sh - vh / 2.0)
    box = (cx - vw / 2.0, cy - vh / 2.0, cx + vw / 2.0, cy + vh / 2.0)
    content = src.crop(tuple(int(round(v)) for v in box)).resize((cw, ch), Image.BILINEAR)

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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("proj")
    ap.add_argument("--canvas", default=None, help="输出画布，默认用录制分辨率")
    ap.add_argument("--padding", type=int, default=None)
    ap.add_argument("--radius", type=int, default=None)
    ap.add_argument("--bg-from", default=None)
    ap.add_argument("--bg-to", default=None)
    ap.add_argument("--preview", type=int, default=0, help="只渲染前 N 帧")
    ap.add_argument("--no-cursor", action="store_true", help="不重绘光标，用于 A/B 对比")
    ap.add_argument("--legacy", action="store_true", help="旧合成路径，A/B 对比用")
    ap.add_argument("--out", default=None)
    ap.add_argument("--encoder", default="hevc_nvenc")
    ap.add_argument("--qp", type=int, default=20)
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

    if a.canvas:
        cw0, ch0 = (int(v) for v in a.canvas.lower().split("x"))
    else:
        cw0, ch0 = src_w, src_h
    pad = a.padding if a.padding is not None else settings.get("padding", 96)
    radius = a.radius if a.radius is not None else settings.get("radius", 24)
    bgc = settings.get("background", {})
    bg_from = a.bg_from or bgc.get("from", "#1a1a2e")
    bg_to = a.bg_to or bgc.get("to", "#0f3460")

    content_w = cw0 - 2 * pad
    content_h = int(round(content_w * src_h / src_w))
    if content_h > ch0 - 2 * pad:
        content_h = ch0 - 2 * pad
        content_w = int(round(content_h * src_w / src_h))
    ox = (cw0 - content_w) // 2
    oy = (ch0 - content_h) // 2

    bg = make_background(cw0, ch0, bg_from, bg_to).convert("RGBA")
    mask = make_round_mask(content_w, content_h, radius)
    margin = 64
    shadow = make_shadow(mask, margin, max(12, radius * 2), 0.45)
    sh_dy = 24
    ctx = ComposeCtx(cw0, ch0, content_w, content_h, ox, oy, radius,
                     bg, shadow, margin, sh_dy, mask)

    frames = zoom["frames"]
    video = os.path.join(media, "video.mkv")
    out = a.out or os.path.join(a.proj, "render.mp4")

    track, clicks = [], []
    if not a.no_cursor:
        events = os.path.join(media, "events.bin")
        if os.path.exists(events):
            vt0 = rec.get("videoT0Us") or rec.get("captureStartUs") or 0
            dur = zoom["durationUs"] / 1e6
            track, clicks = cursorfx.load_track(
                events, vt0, dur, FPS, (vs["x"], vs["y"]), src_w, src_h)
            vis = sum(1 for c in track if c and c[2])
            print(f"光标: {len(track)} 帧轨迹，{vis} 帧可见，点击 {len(clicks)} 次")

    dec_cmd = [a.ffmpeg, "-v", "error", "-i", video,
               "-vf", f"fps={FPS}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           bufsize=content_w * 4 * 4)

    enc_cmd = [a.ffmpeg, "-y", "-v", "error",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{cw0}x{ch0}", "-r", str(FPS),
               "-i", "-",
               "-vf", "format=yuv420p", "-c:v", a.encoder]
    if a.encoder.endswith("_nvenc"):
        enc_cmd += ["-preset", "p5", "-rc", "constqp", "-qp", str(a.qp)]
    else:
        enc_cmd += ["-preset", "fast", "-crf", str(a.qp)]
    enc_cmd += ["-g", "120", out]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                           bufsize=content_w * 4 * 4)

    frame_bytes = src_w * src_h * 3
    limit = a.preview if a.preview > 0 else len(frames)
    limit = min(limit, len(frames))
    written = 0
    last = None

    print(f"渲染: {src_w}x{src_h} -> {cw0}x{ch0}  内容 {content_w}x{content_h}  "
          f"pad {pad}  radius {radius}  frames {limit}  "
          f"路径 {'legacy' if a.legacy else 'fast'}")
    try:
        for i in range(limit):
            buf = dec.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                if last is None:
                    break
                src = last
            else:
                src = Image.fromarray(
                    np.frombuffer(buf, np.uint8).reshape(src_h, src_w, 3), "RGB")
                last = src
            zf = frames[min(i, len(frames) - 1)]
            cur = track[i] if i < len(track) else (track[-1] if track else None)
            pulses = cursorfx.click_pulse(clicks, i / FPS) if clicks else ()
            content, _box = render_content(src, zf, content_w, content_h, cur, pulses)
            if a.legacy:
                canvas = compose_legacy(src, zf, mask, content_w, content_h, ox, oy,
                                        bg, shadow, margin, sh_dy, cur=cur, pulses=pulses)
                enc.stdin.write(canvas.convert("RGB").tobytes())
            else:
                arr = compose_fast(ctx, content)
                enc.stdin.write(arr.tobytes())
            written += 1
            if written % 60 == 0:
                print(f"  {written}/{limit}  frames", flush=True)
    finally:
        try:
            enc.stdin.close()
        except Exception:
            pass
        dec.stdout.close()
        dec.wait()
        err = enc.stderr.read().decode("utf-8", "replace").strip()
        enc.wait()
        if err:
            print("ffmpeg: " + err.splitlines()[-1], file=sys.stderr)

    if written == 0:
        print("失败：没有写出任何帧", file=sys.stderr)
        return 1
    size = os.path.getsize(out) if os.path.exists(out) else 0
    print(f"完成 → {out}  ({written} 帧, {size/1048576:.2f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
