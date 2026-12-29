#!/usr/bin/env python3
"""render —— 把 .ssproj 渲染成带背景/圆角/阴影/自动缩放的成片。

管线：
    ffmpeg 解码 (VFR -> CFR 60, rgba 管道)
        -> 逐帧：按 zoom.json 取 viewport -> crop + LANCZOS 重采样
        -> 圆角 alpha 遮罩 + 预计算阴影 -> 合成到渐变背景
    -> ffmpeg 编码 (NVENC)

为什么不用 ffmpeg 滤镜链：圆角的抗锯齿、外阴影、任意 viewport 的亚像素采样，
用 geq+alphaextract+overlay 拼出来的观感和可维护性都很差，而且预览与导出一致性
无法保证。PIL 自带 LANCZOS / GaussianBlur / rounded mask，一次写对。

用法:
    python tools/render.py fixtures/p0-synthetic.ssproj
    python tools/render.py fixtures/p0-synthetic.ssproj --preview 60
    python tools/render.py fixtures/p0-synthetic.ssproj --canvas 1920x1080 --padding 96
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

FPS = 60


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
    """阴影只依赖 alpha 形状，形状固定 -> 预计算一次，每帧只是 paste。"""
    layer = Image.new("L", (mask.width + 2 * margin, mask.height + 2 * margin), 0)
    layer.paste(mask, (margin, margin))
    layer = layer.filter(ImageFilter.GaussianBlur(blur))
    rgba = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    rgba.putalpha(layer.point(lambda v: int(v * opacity)))
    return rgba


# --------------------------------------------------------------------------
# 单帧合成
# --------------------------------------------------------------------------


def compose(src: Image.Image, zf, mask, cw: int, ch: int, ox: int, oy: int,
            bg: Image.Image, shadow: Image.Image, margin: int, sh_dy: int) -> Image.Image:
    _t, cx, cy, scale = zf
    sw, sh = src.size
    # viewport 尺寸与左上角（与 autozoom 的钳制逻辑保持一致，双保险）
    vw = sw / scale
    vh = sh / scale
    cx = min(max(cx, vw / 2.0), sw - vw / 2.0)
    cy = min(max(cy, vh / 2.0), sh - vh / 2.0)
    box = (cx - vw / 2.0, cy - vh / 2.0, cx + vw / 2.0, cy + vh / 2.0)

    # 放大用 BICUBIC（快 2~3 倍，肉眼无差）；缩小用 LANCZOS 防混叠
    resample = Image.BICUBIC if scale > 1.2 else Image.LANCZOS
    content = src.crop(tuple(int(round(v)) for v in box)).resize((cw, ch), resample)
    content.putalpha(mask)

    canvas = bg.copy()
    canvas.alpha_composite(shadow, dest=(ox - margin, oy - margin + sh_dy))
    canvas.alpha_composite(content, dest=(ox, oy))
    return canvas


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

    # 内容区：按 canvas 比例内缩，保持源宽高比
    content_w = cw0 - 2 * pad
    content_h = int(round(content_w * src_h / src_w))
    if content_h > ch0 - 2 * pad:                      # 高度受限时反过来算
        content_h = ch0 - 2 * pad
        content_w = int(round(content_h * src_w / src_h))
    ox = (cw0 - content_w) // 2
    oy = (ch0 - content_h) // 2

    bg = make_background(cw0, ch0, bg_from, bg_to).convert("RGBA")
    mask = make_round_mask(content_w, content_h, radius)
    margin = 64
    shadow = make_shadow(mask, margin, max(12, radius * 2), 0.45)
    sh_dy = 24

    frames = zoom["frames"]
    video = os.path.join(media, "video.mkv")
    out = a.out or os.path.join(a.proj, "render.mp4")

    # --- 解码：VFR 源 -> 均匀 CFR 60，每帧 i 对应 t = i/60 ---
    dec_cmd = [a.ffmpeg, "-v", "error", "-i", video,
               "-vf", f"fps={FPS}", "-f", "rawvideo", "-pix_fmt", "rgba", "-"]
    dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           bufsize=content_w * 4 * 4)

    # --- 编码 ---
    enc_cmd = [a.ffmpeg, "-y", "-v", "error",
               "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{cw0}x{ch0}", "-r", str(FPS),
               "-i", "-",
               "-vf", "format=yuv420p",
               "-c:v", a.encoder]
    if a.encoder.endswith("_nvenc"):
        enc_cmd += ["-preset", "p5", "-rc", "constqp", "-qp", str(a.qp)]
    else:
        enc_cmd += ["-preset", "fast", "-crf", str(a.qp)]
    enc_cmd += ["-g", "120", out]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                           bufsize=content_w * 4 * 4)

    frame_bytes = src_w * src_h * 4
    limit = a.preview if a.preview > 0 else len(frames)
    limit = min(limit, len(frames))
    written = 0
    last = None

    print(f"渲染: {src_w}x{src_h} -> {cw0}x{ch0}  内容 {content_w}x{content_h}  "
          f"pad {pad}  radius {radius}  frames {limit}")
    try:
        for i in range(limit):
            buf = dec.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                if last is None:
                    break
                src = last                                   # 解码提前结束：重复末帧
            else:
                src = Image.fromarray(
                    np.frombuffer(buf, np.uint8).reshape(src_h, src_w, 4), "RGBA")
                last = src
            zf = frames[min(i, len(frames) - 1)]
            canvas = compose(src, zf, mask, content_w, content_h, ox, oy,
                             bg, shadow, margin, sh_dy)
            enc.stdin.write(canvas.tobytes())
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
