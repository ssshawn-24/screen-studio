#!/usr/bin/env python3
"""gpu_render —— P5：GPU 合成管线，4K 导出的主力路径。

**为什么要这条管线**：CPU/PIL 路径在 4K 上 232 ms/帧（0.11× 实时），拆解是
解码 57 + `fromarray` 43 + crop/resize 94 + 合成 30 + `tobytes` 9。每一项都
随像素数线性增长，靠调参救不回来。GPU 路径把「裁剪 / 缩放 / 圆角 / 定位 /
纯色底」交给 libplacebo（Vulkan），解码交给 CUDA，编码交给 NVENC，CPU 只做
逐帧表达式求值，不碰任何像素。

三条实测得到的硬约束（改代码前务必先读）：

1. **必须分块**。libplacebo 的 `crop_*/pos_*` 是 T 标记选项，能按帧求值，
   于是「逐帧视口」可以写成一条 `if(lt(t,..),a,if(..))` 的表达式。但 AVExpr
   的嵌套深度上限在 96~127 之间（实测 95 层可以、109 层直接
   `Invalid argument`），所以一次最多覆盖 90 帧，每块一个 ffmpeg 进程。
2. **表达式里的逗号必须落在单引号里**。filtergraph 用逗号分隔滤镜，
   `if(lt(t,x),a,b)` 不引号就是语法错误。整张图写进 `.graph` 再走
   `-filter_complex_script`，避免命令行转义的层层叠加。
3. **overlay 的 format 必须显式写 `yuv420`**。默认 `format=auto` 会让它把
   整帧转成 rgba 再覆盖，4K 上多 20 ms/帧（实测 45 → 65 ms）。

**与 CPU 路径的观感差异（有意为之，README「已知限制」里有说明）**：
  - 背景是纯色 `settings.background.from`，没有竖直渐变与高斯阴影；
  - 不画点击脉冲环；
  - 不做动态模糊（GPU 上没有便宜的等价物，见 README）。
  viewport 逐帧缩放、圆角、光标矢量重绘、音频混音与 CPU 路径一致。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

import numpy as np

import audio
import autozoom
import cursorfx
import encoders
import render as cpu            # 别名：本模块自己也导出了 render()，直接 import render 会被遮住

FPS = cpu.FPS
CHUNK = 90                 # if 链深度 = CHUNK-1；实测 95 可、109 不可
GRAPH_EXT = ".graph"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PROBE_CACHE: dict[str, tuple[bool, str]] = {}
_SCRIPT_FLAG_CACHE: dict[str, str] = {}
_HWACCEL_CACHE: dict[str, set[str]] = {}


# --------------------------------------------------------------------------
# 能力探测
# --------------------------------------------------------------------------


def _hwaccels(ffmpeg: str = "ffmpeg") -> set[str]:
    if ffmpeg in _HWACCEL_CACHE:
        return _HWACCEL_CACHE[ffmpeg]
    try:
        h = subprocess.run([ffmpeg, "-hide_banner", "-hwaccels"],
                           capture_output=True, text=True, errors="replace",
                           timeout=30, creationflags=_NO_WINDOW)
        out = {ln.strip().lower() for ln in (h.stdout or "").splitlines()
               if ln.strip() and not ln.strip().endswith(":")}
    except Exception:
        out = set()
    _HWACCEL_CACHE[ffmpeg] = out
    return out


def _script_flag(ffmpeg: str = "ffmpeg") -> str:
    """FFmpeg 9+ 移除了 -filter_complex_script，改用通用语法 -/filter_complex；
    旧版（<=6）只认 -filter_complex_script。按 -h 结果自动选，兼容新旧 FFmpeg。
    """
    if ffmpeg in _SCRIPT_FLAG_CACHE:
        return _SCRIPT_FLAG_CACHE[ffmpeg]
    flag = "-filter_complex_script"
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-h", "filter_complex_script"],
                           capture_output=True, text=True, errors="replace",
                           timeout=15, creationflags=_NO_WINDOW)
        text = (r.stdout or "") + "\n" + (r.stderr or "")
        if "unknown help option" in text.lower():
            flag = "-/filter_complex"
    except Exception:
        pass
    _SCRIPT_FLAG_CACHE[ffmpeg] = flag
    return flag


def decode_candidates(ffmpeg: str = "ffmpeg", enc_name: str = "") -> list[str]:
    """按显卡类型选解码后端顺序，最终都能以 cpu 解码 + libplacebo(Vulkan) 兜底。"""
    hw = _hwaccels(ffmpeg)
    cands: list[str] = []
    if enc_name.endswith("_nvenc") and "cuda" in hw:
        cands.append("cuda")
    if sys.platform == "win32" and "d3d11va" in hw:
        cands.append("d3d11va")
    if "cuda" in hw and "cuda" not in cands and not enc_name.endswith("_amf"):
        cands.append("cuda")
    cands.append("cpu")
    return cands


def _decode_input_args(hw_decode: str) -> list[str]:
    if hw_decode == "cuda":
        return ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    if hw_decode == "d3d11va":
        return ["-hwaccel", "d3d11va", "-hwaccel_output_format", "d3d11"]
    return []


def probe_support(ffmpeg: str = "ffmpeg", enc_name: str = "") -> tuple[bool, str]:
    """返回 (能不能跑, 不能跑的原因)：检查 libplacebo 滤镜与本机 Vulkan 初始化。"""
    if ffmpeg in _PROBE_CACHE:
        return _PROBE_CACHE[ffmpeg]
    try:
        f = subprocess.run([ffmpeg, "-hide_banner", "-filters"],
                           capture_output=True, text=True, errors="replace",
                           timeout=30, creationflags=_NO_WINDOW)
        filters = f.stdout or ""
    except Exception as e:                       # ffmpeg 不在 PATH 等
        return False, f"调不到 ffmpeg（{e}）"
    if "libplacebo" not in filters:
        res = (False, "这个 ffmpeg 没编 libplacebo（需要 gyan 的 full build）")
        _PROBE_CACHE[ffmpeg] = res
        return res
    # 实跑 1 帧 64x64 验 Vulkan/libplacebo 真能初始化（避免无驱动机器假阳性）
    try:
        t = subprocess.run(
            [ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi",
             "-i", "color=c=black:s=64x64:d=0.05:r=30",
             "-vf", "libplacebo=w=64:h=64:format=yuv420p",
             "-frames:v", "1", "-f", "rawvideo", "-"],
            capture_output=True, timeout=30, creationflags=_NO_WINDOW,
        )
        if t.returncode != 0 or not t.stdout:
            err = (t.stderr or b"").decode("utf-8", "replace").strip()
            last = (err.splitlines() or ["libplacebo 初始化失败"])[-1]
            res = (False, f"libplacebo/Vulkan 不可用（{last}）")
            _PROBE_CACHE[ffmpeg] = res
            return res
    except Exception as e:
        return False, f"libplacebo 探测异常（{e}）"
    res = (True, "")
    _PROBE_CACHE[ffmpeg] = res
    return res


# --------------------------------------------------------------------------
# 逐帧表达式
# --------------------------------------------------------------------------


def chain(vals: list[float], fps: int = FPS) -> str:
    """把「每帧一个数」压成一条 if 链。

    边界取两帧之间的中点：帧 k 的 t 正好是 k/fps，用中点比较不会在浮点上抖动。
    链的深度 = len(vals)-1，必须 < 96（见模块开头第 1 条）。
    """
    expr = f"{vals[-1]:.4f}"
    for k in range(len(vals) - 2, -1, -1):
        expr = f"if(lt(t,{(k + 0.5) / fps:.6f}),{vals[k]:.4f},{expr})"
    return expr


def viewport_rects(frames: list, start: int, n: int, src_w: int, src_h: int,
                   fit_w: float, fit_h: float) -> list[tuple]:
    """取 n 帧的整数裁剪框 (x, y, w, h)，宽高取偶数（nv12 的色度对齐要求）。

    支持每帧独立自定义视口 (vw, vh)，自动钳制在源画面内不越界。
    """
    out = []
    for k in range(n):
        fr = frames[min(start + k, len(frames) - 1)]
        cx, cy = fr[1], fr[2]
        vw, vh = autozoom.frame_viewport(fr, fit_w, fit_h)
        cx = min(max(cx, vw / 2.0), src_w - vw / 2.0)
        cy = min(max(cy, vh / 2.0), src_h - vh / 2.0)
        w = max(2, int(round(vw)) & ~1)
        h = max(2, int(round(vh)) & ~1)
        w = min(w, src_w & ~1)
        h = min(h, src_h & ~1)
        x = min(max(int(round(cx - vw / 2.0)), 0), src_w - w)
        y = min(max(int(round(cy - vh / 2.0)), 0), src_h - h)
        out.append((x, y, w, h))
    return out


def cursor_positions(track: list, start: int, n: int) -> tuple[list[float], list[float]]:
    """光标在**源图坐标系**里的逐帧位置，不可见时推到画面外。

    用「推到 -2000」而不是再开一条 overlay enable 链：enable 也是一条同深度的
    表达式链，能省就省，而且 overlay 在画面外的成本是 0。
    """
    xs, ys = [], []
    for k in range(n):
        c = track[start + k] if start + k < len(track) else None
        if c and c[2]:
            xs.append(round(c[0], 2))
            ys.append(round(c[1], 2))
        else:
            xs.append(-2000.0)
            ys.append(-2000.0)
    return xs, ys


# --------------------------------------------------------------------------
# 滤镜图
# --------------------------------------------------------------------------


def build_graph(geo: dict, frames: list, track: list, start: int, n: int,
                bg_from: str, radius: int, sprite_hw: tuple[int, int],
                hw_decode: str = "cuda") -> str:
    """一块 n 帧的完整滤镜图。

    链路：cuda/d3d11va/cpu 解码 -> (hwdownload) -> fps=60 定帧 -> 光标 overlay（源图空间）
          -> libplacebo（逐帧裁剪/缩放/定位/圆角/纯色底）-> yuv420p
    `setpts=PTS-STARTPTS` 保证 t 从 0 开始：分段时用了 -ss，PTS 起点不一定是 0，
    而表达式链是按「块内第几帧」生成的。
    """
    src_w, src_h = geo["src_w"], geo["src_h"]
    cw, ch = geo["cw"], geo["ch"]
    tw, th, ox, oy = geo["content_w"], geo["content_h"], geo["ox"], geo["oy"]
    fit_w, fit_h = geo["fit_w"], geo["fit_h"]
    pad = int(geo.get("pad", min(ox, oy)))

    rects = viewport_rects(frames, start, n, src_w, src_h, fit_w, fit_h)
    cxv = [float(r[0]) for r in rects]
    cyv = [float(r[1]) for r in rects]
    cwv = [float(r[2]) for r in rects]
    chv = [float(r[3]) for r in rects]

    # 逐帧内容框：遇到自定义比例段时用 libplacebo 动态 pos_* 无拉伸平滑变形
    pos_rects = [autozoom.content_rect(cw, ch, r[2] / max(r[3], 1.0), pad) for r in rects]
    same_pos = len(set(pos_rects)) == 1
    if same_pos:
        ptw, pth, pox, poy = pos_rects[0]
        pos_expr = f":pos_x={pox}:pos_y={poy}:pos_w={ptw}:pos_h={pth}"
        min_side = float(min(ptw, pth))
    else:
        pos_expr = (
            f":pos_x='{chain([float(p[2]) for p in pos_rects])}'"
            f":pos_y='{chain([float(p[3]) for p in pos_rects])}'"
            f":pos_w='{chain([float(p[0]) for p in pos_rects])}'"
            f":pos_h='{chain([float(p[1]) for p in pos_rects])}'"
        )
        min_side = float(min(min(p[0], p[1]) for p in pos_rects))

    # 圆角半径归一化到内容的短边，与 CPU 路径的「radius 像素」等价
    rounding = max(0.0, min(0.5, radius / max(1.0, min_side)))
    lp = (f"libplacebo=w={cw}:h={ch}"
          f":crop_x='{chain(cxv)}':crop_y='{chain(cyv)}'"
          f":crop_w='{chain(cwv)}':crop_h='{chain(chv)}'"
          f"{pos_expr}"
          f":corner_rounding={rounding:.5f}:fillcolor={bg_from}"
          f":extra_opts='upscaler=bilinear:downscaler=bilinear'"
          f":format=yuv420p")

    dl = "hwdownload," if hw_decode in ("cuda", "d3d11va") else ""
    head = f"[0:v]{dl}format=nv12,setpts=PTS-STARTPTS,fps={FPS}[base]"
    if track:
        xs, ys = cursor_positions(track, start, n)
        return (
            f"{head};"
            f"[1:v]format=rgba[cur];"
            f"[base][cur]overlay=x='{chain(xs)}':y='{chain(ys)}':shortest=1"
            f":format=yuv420 [ov];"
            f"[ov]{lp}[v]"
        )
    return f"{head};[base]{lp}[v]"


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------


def _run(cmd: list[str]) -> tuple[int, str]:
    r = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW)
    return r.returncode, (r.stderr or b"").decode("utf-8", "replace").strip()


def render(cfg: dict) -> int:
    """跑完一条 GPU 渲染。返回 0 成功 / 1 失败 / 2 环境不支持（调用方可回退 CPU）。"""
    proj = cfg["proj"]
    out = cfg["out"]
    ffmpeg = cfg["ffmpeg"]
    geo = cfg["geo"]
    frames = cfg["frames"]
    track = cfg["track"]
    start = cfg.get("start", 0)
    total = len(frames)
    end = total if cfg.get("preview", 0) <= 0 else min(total, start + cfg["preview"])
    if end <= start:
        print(f"GPU 管线: 帧区间为空（start {start} / end {end}）", file=sys.stderr)
        return 1

    tmp = os.path.join(os.path.dirname(os.path.abspath(out)), ".ssr_gpu")
    os.makedirs(tmp, exist_ok=True)      # 不用 mkdtemp：见 render.py 的备注（ACL）

    # 光标精灵：**源图尺度**下高度恒为 CURSOR_BASE。
    # libplacebo 随后按 viewport 缩放它，放大后正好等于 CPU 路径的
    # CURSOR_BASE * (content_w / vw)，两条路径的光标大小一致。
    sprite_path = None
    sprite_hw = (0, 0)
    if track:
        cbase = max(12, int(round(cpu.CURSOR_BASE * float(cfg.get("cursor_size", 1.0)))))
        sprite = cursorfx.make_cursor(cbase)
        sprite_hw = sprite.size
        sprite_path = os.path.join(tmp, "cursor.rgba")
        with open(sprite_path, "wb") as f:
            f.write(np.asarray(sprite, np.uint8).tobytes())

    enc = encoders.encoder_args(cfg["enc_name"], qp=cfg["qp"], mode="render")
    src_video = cfg["video"]
    script_flag = _script_flag(ffmpeg)
    candidates = decode_candidates(ffmpeg, cfg["enc_name"])
    hw_decode: str | None = None

    parts = []
    t_all = time.perf_counter()
    done = 0
    for s in range(start, end, CHUNK):
        n = min(CHUNK, end - s)
        gpath = os.path.join(tmp, "chunk.graph")
        part = os.path.join(tmp, f"part{len(parts):03d}.mp4")

        try_decs = [hw_decode] if hw_decode is not None else candidates
        rc, err, dt = 1, "", 0.0
        for dec_mode in try_decs:
            with open(gpath, "w", encoding="utf-8") as f:
                f.write(build_graph(geo, frames, track, s, n, cfg["bg_from"],
                                    cfg["radius"], sprite_hw, hw_decode=dec_mode))
            cmd = [ffmpeg, "-y", "-v", "error"]
            if s > 0:
                cmd += ["-ss", f"{s / FPS:.6f}"]
            cmd += _decode_input_args(dec_mode) + ["-i", src_video]
            if sprite_path:
                cmd += ["-stream_loop", "-1", "-f", "rawvideo", "-pix_fmt", "rgba",
                        "-s", f"{sprite_hw[0]}x{sprite_hw[1]}", "-r", str(FPS),
                        "-i", sprite_path]
            cmd += [script_flag, gpath, "-map", "[v]", "-frames:v", str(n)]
            cmd += enc + ["-g", "120", part]

            t0 = time.perf_counter()
            rc, err = _run(cmd)
            dt = time.perf_counter() - t0
            if rc == 0:
                if hw_decode is None:
                    hw_decode = dec_mode
                break
            if hw_decode is None and len(try_decs) > 1:
                last = (err.splitlines() or [""])[-1]
                print(f"  GPU 解码 {dec_mode} 不可用（{last}），尝试下一后端 …", flush=True)

        if rc != 0:
            last = (err.splitlines() or [""])[-1]
            print(f"GPU 管线 块 {len(parts)}（帧 {s}..{s + n}）失败: {last}", file=sys.stderr)
            if not parts:
                shutil.rmtree(tmp, ignore_errors=True)
                return 2                    # 一块都没成，大概率是环境问题 → 回退 CPU
            return 1
        parts.append(part)
        done += n
        print(f"  GPU 块 {len(parts):2d} ({hw_decode}): 帧 {s}..{s + n}  "
              f"{1000 * dt / n:5.1f} ms/帧  累计 {done}/{end - start}", flush=True)

    # 拼接（-c copy 无损，块之间没有重编码损失）
    if len(parts) == 1:
        video_only = parts[0]
    else:
        listfile = os.path.join(tmp, "list.txt")
        with open(listfile, "w", encoding="utf-8") as f:
            for p in parts:
                f.write("file '" + p.replace("\\", "/") + "'\n")
        video_only = os.path.join(tmp, "video.mp4")
        rc, err = _run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0",
                        "-i", listfile, "-c", "copy", video_only])
        if rc != 0:
            print("GPU 管线 拼接失败: " + (err.splitlines() or [""])[-1], file=sys.stderr)
            return 1

    # 音频：与 CPU 路径共用 audio.build_mix，视频流原样 copy 不重编
    tracks = cfg.get("audio_tracks") or []
    if tracks:
        dur_s = (end - start) / FPS
        a_inputs, a_filter, a_count = audio.build_mix(
            tracks, proj, cfg["video_t0_us"], start / FPS, dur_s, cfg.get("audio_cfg"))
    else:
        a_inputs, a_filter, a_count = [], "", 0

    if a_count:
        cmd = [ffmpeg, "-y", "-v", "error", "-i", video_only] + a_inputs
        cmd += ["-filter_complex", a_filter, "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", audio.AAC_BITRATE,
                "-ar", str(audio.SAMPLE_RATE), "-ac", str(audio.CHANNELS),
                "-movflags", "+faststart", out]
        rc, err = _run(cmd)
        if rc != 0:
            print("GPU 管线 混音失败: " + (err.splitlines() or [""])[-1], file=sys.stderr)
            return 1
        print(f"音频: {a_count} 轨混入 {audio.summary(tracks)} → AAC {audio.AAC_BITRATE}")
    else:
        shutil.move(video_only, out)

    shutil.rmtree(tmp, ignore_errors=True)
    dt = time.perf_counter() - t_all
    frames_n = end - start
    size = os.path.getsize(out) if os.path.exists(out) else 0
    print(f"完成 → {out}  ({size / 1048576:.2f} MiB)")
    print(f"GPU 管线: {frames_n} 帧 / {dt:.2f}s = {frames_n / dt:.2f} fps"
          f"（{1000 * dt / frames_n:.1f} ms/帧，{frames_n / dt / FPS:.2f}× 实时）")
    return 0
