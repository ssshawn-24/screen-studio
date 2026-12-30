#!/usr/bin/env python3
"""audio —— 音频双轨：设备枚举、采集参数、时间对齐、降噪与混音滤镜。

P4 的三条设计决定：

1. **双轨各落一个文件，录制端不混音**。系统声音和麦克风是两个独立 ffmpeg 进程，
   各自写成 FLAC。理由：只有分开存，导出时才能分别调音量 / 静音 / 降噪；
   录制端一旦混成一轨，削波、单轨没声、麦克风爆音都无法在后期补救。
2. **每个文件记自己的墙钟锚点 `t0Us`**，与视频的 `videoT0Us` 同源（QPC 微秒）。
   对齐只有一条公式：

       audio_file_time = video_time + (videoT0Us - audioT0Us)

   两个进程的启动延迟完全不同（dshow 打开设备约 100ms，ddagrab 冷启动约 1s），
   所以不能假设"同时启动 = 同时开始"。
3. **降噪放在导出端**。录制端做 DSP 会永久损失原始音频；`afftdn`（内置）或
   `arnndn`（需自备模型）在渲染时按设置施加，改参数重出即可，符合
   "编辑只改参数、从不重新解码"的总原则。
"""

from __future__ import annotations

import json
import os
import re
import subprocess

SAMPLE_RATE = 48000
CHANNELS = 2
AAC_BITRATE = "192k"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

TRACK_LABELS = {"system": "系统声音", "mic": "麦克风"}

# 系统声音在 Windows 上没有原生回环设备，必须依赖"立体声混音"或虚拟声卡。
# 这里只做名字匹配给个合理缺省值，用户随时可以在界面里改。
_SYSTEM_HINTS = (
    "stereo mix", "立体声混音", "what u hear", "what you hear",
    "virtual-audio-capturer", "vb-audio", "voicemeeter", "cable output",
    "loopback", "混音",
)
_MIC_HINTS = ("microphone", "mic", "麦克风", "array", "阵列")


def label(kind: str) -> str:
    return TRACK_LABELS.get(kind, kind)


# --------------------------------------------------------------------------
# 设备
# --------------------------------------------------------------------------


def list_devices(ffmpeg: str = "ffmpeg", timeout: float = 20.0) -> list[str]:
    """列出 dshow 录音设备名。

    ffmpeg 的 -list_devices 把结果写到 stderr 并以**非 0 退出**（因为 dummy 输入
    打不开），所以不能按返回码判断成败，只能解析文本。
    """
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True, timeout=timeout, text=True, errors="replace",
            creationflags=_NO_WINDOW,
        )
    except Exception:
        return []
    out, seen = [], set()
    for line in ((r.stderr or "") + (r.stdout or "")).splitlines():
        if "(audio)" not in line:
            continue
        m = re.search(r'"([^"]+)"\s*\(audio\)', line)
        if not m:
            continue
        name = m.group(1)
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def pick_defaults(devices: list[str]) -> dict:
    """从设备列表里猜一组缺省：系统声音优先回环设备，麦克风优先录音设备。"""
    lower = [(d, d.lower()) for d in devices]

    def first(hints) -> str | None:
        for dev, low in lower:
            if any(h in low for h in hints):
                return dev
        return None

    sys_dev = first(_SYSTEM_HINTS)
    mic_dev = first(_MIC_HINTS)
    if mic_dev == sys_dev:
        mic_dev = None
    if mic_dev is None:
        mic_dev = next((d for d in devices if d != sys_dev), None)
    return {"system": sys_dev, "mic": mic_dev}


def capture_cmd(device: str, out_path: str, ffmpeg: str = "ffmpeg",
                sample_rate: int = SAMPLE_RATE, channels: int = CHANNELS,
                buffer_ms: int = 100) -> list[str]:
    """一条音轨的采集命令。FLAC 无损、体积约为 WAV 的 55%，采集端 CPU 可忽略。"""
    return [
        ffmpeg, "-hide_banner", "-y", "-loglevel", "error", "-nostats",
        # 20ms 一报：t0 锚点的粒度就是它。100ms 会把对齐误差放大到一帧以上。
        "-progress", "pipe:1", "-stats_period", "0.02",
        "-f", "dshow", "-audio_buffer_size", str(buffer_ms),
        "-i", f"audio={device}",
        "-vn", "-ac", str(channels), "-ar", str(sample_rate),
        "-c:a", "flac", "-compression_level", "5",
        out_path,
    ]


def probe(path: str, ffprobe: str = "ffprobe") -> dict:
    """返回 {durationUs, sampleRate, channels, codec}，失败时返回空字典。"""
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,sample_rate,channels:format=duration",
             "-of", "json", path],
            capture_output=True, text=True, timeout=20, errors="replace",
            creationflags=_NO_WINDOW,
        )
        if r.returncode != 0:
            return {}
        data = json.loads(r.stdout or "{}")
        st = (data.get("streams") or [{}])[0]
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        return {
            "durationUs": int(round(dur * 1e6)),
            "sampleRate": int(st.get("sample_rate") or 0),
            "channels": int(st.get("channels") or 0),
            "codec": st.get("codec_name") or "",
        }
    except Exception:
        return {}


# --------------------------------------------------------------------------
# 混音滤镜
# --------------------------------------------------------------------------


def _escape_model(path: str) -> str:
    # filtergraph 里的 Windows 路径：反斜杠转义 + 盘符冒号转义
    return path.replace("\\", "/").replace(":", "\\:")


def track_chain(path: str, delta_s: float, seg_start_s: float,
                dur_s: float, volume: float = 1.0, offset_ms: int = 0,
                denoise: bool = False, rnnoise_model: str = "",
                sample_rate: int = SAMPLE_RATE) -> tuple[list[str], str]:
    """一条音轨的输入参数与滤镜链。

    delta_s     = (audioT0Us - videoT0Us) / 1e6，音频比视频晚为正
    seg_start_s = 本段在视频时间轴上的起点（分段并行 / --preview 用）
    offset_ms   = 手动微调：正数让音频更晚，负数提前

    正 delta（音频晚开始）→ 补静音；负 delta（音频早开始）→ 掐头。
    """
    seek = seg_start_s - delta_s
    delay_ms = 0.0
    if seek < 0.0:
        delay_ms = -seek * 1000.0
        seek = 0.0
    if offset_ms:
        if offset_ms < 0:
            seek = max(0.0, seek - offset_ms / 1000.0)
        else:
            delay_ms += offset_ms

    args: list[str] = []
    if seek > 1e-4:
        args += ["-ss", f"{seek:.6f}"]
    args += ["-i", path]

    chain = [f"aresample={sample_rate}"]
    if delay_ms >= 1.0:
        # all=1 必须加：否则 adelay 只补第一个声道
        chain.append(f"adelay={int(round(delay_ms))}:all=1")
    chain += [f"atrim=end={dur_s:.6f}", "asetpts=PTS-STARTPTS"]
    if denoise:
        if rnnoise_model and os.path.exists(rnnoise_model):
            chain.append("arnndn=m=" + _escape_model(os.path.abspath(rnnoise_model)))
        else:
            # afftdn 是 ffmpeg 内置的谱减降噪，不需要外挂模型；
            # arnndn 效果更好但 ffmpeg 不自带 .rnnn 模型，必须用户指定。
            chain.append("afftdn=nf=-25:nr=12")
        chain.append("highpass=f=80")
    chain.append(f"volume={volume:.3f}")
    chain.append(f"apad=whole_dur={dur_s:.6f}")
    return args, ",".join(chain)


def build_mix(tracks: list[dict], proj_root: str, video_t0_us: int,
              seg_start_s: float, dur_s: float, settings: dict | None,
              limiter: float = 0.95) -> tuple[list[str], str, int]:
    """把 project.json 里的音轨列表变成 (输入参数, filter_complex, 输入数)。

    约定：视频 rawvideo 是输入 0，音频从输入 1 开始编号，所以返回的
    filter_complex 里引用的是 [1:a]、[2:a]……
    """
    settings = settings or {}
    inputs: list[str] = []
    chains: list[str] = []
    labels: list[str] = []
    n = 0

    for tr in tracks:
        kind = tr.get("kind") or "mic"
        cfg = settings.get(kind) or {}
        if cfg.get("muted"):
            continue
        try:
            vol = float(cfg.get("volume", 1.0))
        except (TypeError, ValueError):
            vol = 1.0
        if vol <= 0.0:
            continue

        path = tr.get("file") or ""
        if not os.path.isabs(path):
            path = os.path.join(proj_root, path)
        if not os.path.exists(path):
            continue

        t0 = tr.get("t0Us") or video_t0_us
        delta_s = (t0 - video_t0_us) / 1e6
        args, chain = track_chain(
            path, delta_s, seg_start_s, dur_s, vol,
            int(cfg.get("offsetMs") or 0),
            bool(cfg.get("denoise")) and kind == "mic",
            str(cfg.get("rnnoiseModel") or ""),
        )
        inputs += args
        label = f"a{n}"
        chains.append(f"[{n + 1}:a]{chain}[{label}]")
        labels.append(f"[{label}]")
        n += 1

    if n == 0:
        return [], "", 0

    # normalize=0：保留各轨原始电平，最后用 limiter 防削波。
    # 默认的 amix 归一化会把"只有麦克风在说话"的段落整体压小 6dB，听感很怪。
    mix = (f"{''.join(labels)}amix=inputs={n}:duration=longest:normalize=0,"
           f"alimiter=limit={limiter:.2f},aresample={SAMPLE_RATE}[aout]")
    return inputs, ";".join(chains + [mix]), n


def summary(tracks: list[dict]) -> str:
    if not tracks:
        return "无音频"
    parts = []
    for tr in tracks:
        kind = tr.get("kind") or "?"
        dur = (tr.get("durationUs") or 0) / 1e6
        parts.append(f"{label(kind)} {dur:.1f}s")
    return " + ".join(parts)
