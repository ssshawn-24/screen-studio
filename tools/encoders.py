#!/usr/bin/env python3
"""encoders —— 视频编码器探测与参数。

为什么需要这一层：同一个程序要同时跑在两类机器上
  - 开发机（NVIDIA）：hevc_nvenc
  - 目标机 RX 6750 GRE（AMD RDNA2）：只有 hevc_amf / h264_amf，没有 NVENC
    （而且 RDNA2 不支持 AV1 硬件编码，不要试 av1_amf）

所以不能把编码器写死在参数里，必须**启动时探测**：拿 256x144 的一帧去试编码，
返回码为 0 才算这个编码器真的能用（ffmpeg -encoders 里列出来的不代表硬件支持）。

顺序按"哪个更快/画质更好"排，第一个探测通过的就是它。
"""

from __future__ import annotations

import subprocess

# 录制中间件：只需要低延迟、高码率、近无损
# h264_amf 放在 hevc_amf 之后：部分 AMD 机器 HEVC 硬编不可用但 H.264 正常，
# 有它兜底至少不会掉到 CPU 软编。
CAPTURE_CANDIDATES = [
    "hevc_nvenc",
    "hevc_amf",
    "h264_amf",
    "hevc_qsv",
    "libx265",
    "libx264",
]

# 导出：多了 H.264 兜底（有些机器 HEVC 硬编有问题但 H.264 正常）
RENDER_CANDIDATES = [
    "hevc_nvenc",
    "hevc_amf",
    "h264_nvenc",
    "h264_amf",
    "hevc_qsv",
    "libx265",
    "libx264",
]

_LABELS = {
    "hevc_nvenc": "NVIDIA NVENC (HEVC)",
    "h264_nvenc": "NVIDIA NVENC (H.264)",
    "hevc_amf": "AMD AMF (HEVC)",
    "h264_amf": "AMD AMF (H.264)",
    "hevc_qsv": "Intel QSV (HEVC)",
    "libx265": "CPU x265",
    "libx264": "CPU x264",
}


def label(name: str) -> str:
    return _LABELS.get(name, name)


def is_software(name: str) -> bool:
    return name.startswith("lib")


def encoder_args(name: str, qp: int = 18, mode: str = "capture") -> list[str]:
    """返回 `-c:v ...` 这一段参数。

    mode="capture" 偏向低延迟（nvenc 用 ull、amf 用 speed）；
    mode="render"  偏向画质（amf 用 balanced）。
    """
    if name.endswith("_nvenc"):
        args = ["-c:v", name, "-preset", "p5"]
        if mode == "capture":
            args += ["-tune", "ull"]
        args += ["-rc", "constqp", "-qp", str(qp)]
        return args

    if name.endswith("_amf"):
        quality = "speed" if mode == "capture" else "balanced"
        return ["-c:v", name, "-quality", quality,
                "-rc", "cqp", "-qp_i", str(qp), "-qp_p", str(qp)]

    if name.endswith("_qsv"):
        return ["-c:v", name, "-global_quality", str(qp), "-preset", "veryfast"]

    # 软件编码：qp 18 对应 crf 14 左右
    crf = max(0, qp - 4)
    preset = "ultrafast" if mode == "capture" else "veryfast"
    return ["-c:v", name, "-preset", preset, "-crf", str(crf)]


_SOFT_SRC = ["-f", "lavfi", "-i", "testsrc2=d=0.1:s=256x144:r=15"]
# 与真实录制完全一致的输入路径：D3D11 硬件帧 -> CPU 下载
_CAP_SRC = ["-f", "lavfi", "-i", "ddagrab=output_idx=0:framerate=30",
            "-vf", "hwdownload,format=bgra,format=yuv420p", "-frames:v", "10"]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _try_encode(src: list[str], name: str, ffmpeg: str, timeout: float) -> bool:
    cmd = [ffmpeg, "-hide_banner", "-v", "error", "-nostdin"] + src
    cmd += encoder_args(name, qp=25)
    cmd += ["-pix_fmt", "yuv420p", "-f", "matroska", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_NO_WINDOW)
    except Exception:
        return False
    return r.returncode == 0 and len(r.stdout) > 512


def probe(name: str, ffmpeg: str = "ffmpeg", timeout: float = 25.0) -> bool:
    """真的编码一段：返回码 0 且真的产出了字节才算可用。

    两个坑：
    1. 不能用 `-f null -`：null muxer 对部分硬件编码器会报
       "Nothing was written into output file"，造成假阴性。走真封装才准。
    2. AMF 对**软件帧**（testsrc2）会拒绝初始化，但对 D3D11 硬件帧正常。
       所以 AMF 类编码器在软帧失败后，必须用与录制一致的 ddagrab 路径复验，
       否则目标机（6750GRE）会被误判成"无硬编"，掉到 CPU 的 libx265 上。
    """
    if _try_encode(_SOFT_SRC, name, ffmpeg, timeout):
        return True
    if name.endswith("_amf"):
        return _try_encode(_CAP_SRC, name, ffmpeg, timeout)
    return False


def select(prefer: str = "auto", mode: str = "capture", ffmpeg: str = "ffmpeg",
           verbose: bool = True) -> str:
    """返回一个确实可用的编码器名。prefer 不是 auto 时优先试它。"""
    cands = CAPTURE_CANDIDATES if mode == "capture" else RENDER_CANDIDATES
    if prefer and prefer != "auto":
        cands = [prefer] + [c for c in cands if c != prefer]

    tried = []
    for name in cands:
        ok = probe(name, ffmpeg)
        tried.append(f"{name}={'ok' if ok else 'no'}")
        if ok:
            if verbose:
                print(f"编码器: {name} ({label(name)})  [探测 {', '.join(tried)}]")
            return name
    raise RuntimeError(
        "没有可用的视频编码器。已尝试: " + ", ".join(tried)
        + "\n请确认 ffmpeg 可用，或显式指定 --encoder libx264"
    )


def all_available(ffmpeg: str = "ffmpeg", mode: str = "capture") -> list[str]:
    cands = CAPTURE_CANDIDATES if mode == "capture" else RENDER_CANDIDATES
    return [n for n in cands if probe(n, ffmpeg)]
