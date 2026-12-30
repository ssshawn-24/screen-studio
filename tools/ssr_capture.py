#!/usr/bin/env python3
"""P0 录制器 —— Python 参考实现。

与 crates/ 下的 Rust 版本**字节级兼容**：同一套 events.bin / frames.idx /
project.json 布局。存在理由：本机没有 MSVC 链接器（无 VS Build Tools / LLVM /
MinGW，且无法联网安装），Rust 代码只能 `cargo check` 通过而无法链接成 exe。
用 Python 等价实现把 P0 链路跑通并产出 fixtures，装好 Build Tools 后
`cargo build` 出的 ssr-record 行为与此完全一致。

用法：
    python tools/ssr_capture.py -o out.ssproj -d 0 -t 10
    python tools/ssr_capture.py -o out.ssproj -d 0          # 回车停止
    python tools/ssr_capture.py -o out.ssproj -t 10 --audio both
    python tools/ssr_capture.py -o out.ssproj -t 10 --audio mic --mic-device "麦克风"
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import struct
import subprocess
import sys
import threading
import time

import audio
import encoders

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --------------------------------------------------------------------------
# 二进制布局（务必与 crates/events、crates/capture 保持一致）
# --------------------------------------------------------------------------

EV_MAGIC = 0x53535201
EV_HEADER = struct.Struct("<IHHqiiII")  # magic,ver,flags,t0_us,x,y,w,h   = 32B
EV_REC = struct.Struct("<qb3xiiii4x")   # t_us,kind,pad,a,b,c,d,pad        = 32B

IDX_MAGIC = 0x46584E44
IDX_HEADER = struct.Struct("<IHHq")     # magic,ver,pad,count              = 16B
IDX_REC = struct.Struct("<qqII")        # pts_us,dur_us,key,pad            = 24B

KIND_CURSOR, KIND_BUTTON, KIND_GAP = 1, 2, 3
FLAG_VISIBLE = 1

BUTTON_VKS = [(1, 0x01), (2, 0x02), (3, 0x04), (4, 0x05), (5, 0x06)]

# --------------------------------------------------------------------------
# Win32
# --------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
winmm = ctypes.WinDLL("winmm")


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class CURSORINFO(ctypes.Structure):
    # 只用基础 ctypes 类型：ctypes.wintypes 是独立子模块，PyInstaller 分析不到
    # （tools/*.py 是 --add-data 带进来的数据文件，不做依赖分析），打包版会
    # 在 import 阶段就 ImportError，录制直接失败。
    _fields_ = [
        ("cbSize", ctypes.c_uint32),        # DWORD
        ("flags", ctypes.c_uint32),         # DWORD
        ("hCursor", ctypes.c_void_p),       # HANDLE
        ("ptScreenPos", POINT),
    ]


user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4


def enable_dpi_awareness() -> None:
    try:
        user32.SetProcessDpiAwarenessContext(
            ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 & 0xFFFFFFFFFFFFFFFF)
        )
    except Exception:
        pass


def virtual_screen() -> tuple[int, int, int, int]:
    return (
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def now_us() -> int:
    """QPC 同源的高精度单调时钟，微秒。"""
    return time.perf_counter_ns() // 1000


def as_i32(u: int) -> int:
    """句柄是无符号的；事件格式把它按 u32 位模式存进 i32 槽位。"""
    u &= 0xFFFFFFFF
    return u - 0x100000000 if u > 0x7FFFFFFF else u


def sample_cursor() -> tuple[int, int, int, bool]:
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    ok = user32.GetCursorInfo(ctypes.byref(ci))
    return (
        ci.ptScreenPos.x,
        ci.ptScreenPos.y,
        as_i32(int(ci.hCursor or 0)),
        bool(ok and (ci.flags & 1)),
    )


def key_down(vk: int) -> bool:
    return (user32.GetAsyncKeyState(vk) & 0x8000) != 0


# --------------------------------------------------------------------------
# 采样线程
# --------------------------------------------------------------------------


class Sampler(threading.Thread):
    """固定频率采样；落后时重新对齐而不是追赶，避免采样率爆炸。"""

    def __init__(self, hz: int, fn, name: str):
        super().__init__(name=name, daemon=True)
        self.period = 1.0 / max(hz, 1)
        self.fn = fn
        # 注意不能叫 _stop：会覆盖 Thread._stop() 内部方法，join 时炸
        self._halt = threading.Event()
        self.err: Exception | None = None

    def run(self) -> None:
        nxt = time.perf_counter()
        while not self._halt.is_set():
            try:
                self.fn()
            except Exception as e:  # 采样线程绝不能静默死亡
                print(f"  [sampler {self.name}] 采样异常: {e!r}", file=sys.stderr)
                self.err = e
                break
            nxt += self.period
            now = time.perf_counter()
            if nxt > now:
                time.sleep(nxt - now)
            else:
                nxt = now

    def stop(self) -> None:
        self._halt.set()
        self.join(timeout=2.0)


# --------------------------------------------------------------------------
# 事件写入
# --------------------------------------------------------------------------


class EventSink:
    def __init__(self, path: str, screen: tuple[int, int, int, int]):
        self.path = path
        self.screen = screen
        self.records: list[bytes] = []
        self.lock = threading.Lock()
        self.t0 = now_us()

    def cursor(self) -> None:
        x, y, h, vis = sample_cursor()
        rec = EV_REC.pack(
            now_us(), KIND_CURSOR, x, y, h, FLAG_VISIBLE if vis else 0
        )
        with self.lock:
            self.records.append(rec)

    def button(self, t_us: int, btn: int, down: bool, x: int, y: int) -> None:
        rec = EV_REC.pack(t_us, KIND_BUTTON, btn, 1 if down else 0, x, y)
        with self.lock:
            self.records.append(rec)

    def close(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "wb") as f:
            f.write(
                EV_HEADER.pack(
                    EV_MAGIC, 1, 0, self.t0,
                    self.screen[0], self.screen[1],
                    self.screen[2] & 0xFFFFFFFF, self.screen[3] & 0xFFFFFFFF,
                )
            )
            for r in self.records:
                f.write(r)


# --------------------------------------------------------------------------
# ffmpeg 命令（与 crates/capture::build_args 等价）
# --------------------------------------------------------------------------

ENCODERS = {
    # 仅保留名字供 argparse 的 choices 使用；真实参数由 encoders.encoder_args 生成
    "hevc_nvenc": [],
    "hevc_amf": [],
    "h264_nvenc": [],
    "h264_amf": [],
    "hevc_qsv": [],
    "libx265": [],
    "libx264": [],
}


def build_args(out: str, display: int, fps: int, encoder: str,
               seconds: float | None, qp: int = 18) -> list[str]:
    a = ["-hide_banner", "-y", "-loglevel", "warning", "-nostats"]
    # -progress 走 stdout 且不受 loglevel 抑制：用它拿到第一帧真正到达的时刻，
    # 这才是视频 t=0 的墙钟锚点。进程启动时刻比它早 ~900ms（d3d11 + ddagrab 冷启动）。
    a += ["-progress", "pipe:1", "-stats_period", "0.1"]
    a += ["-f", "lavfi", "-i",
          f"ddagrab=output_idx={display}:framerate={fps}:draw_mouse=0"]
    a += ["-vf", "hwdownload,format=bgra,"
                 "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"]
    a += encoders.encoder_args(encoder, qp=qp, mode="capture")
    a += ["-pix_fmt", "yuv420p", "-g", "120"]
    a += ["-fps_mode", "passthrough"]
    a += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    if seconds is not None:
        # 主控是墙钟（以首帧为原点）；-t 只做宽松兜底，防止 CLI 崩溃后 ffmpeg 无限录
        a += ["-t", f"{seconds + 10:g}"]
    a.append(out)
    return a


# --------------------------------------------------------------------------
# frames.idx
# --------------------------------------------------------------------------


def probe_frame_index(video: str, ffprobe: str = "ffprobe") -> list[tuple[int, int, bool]]:
    r = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "packet=pts_time,duration_time,flags",
         "-of", "compact=p=0:nk=0", video],
        capture_output=True, text=True, creationflags=_NO_WINDOW,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {r.stderr.strip()}")
    frames: list[tuple[int, int, bool]] = []
    for line in r.stdout.splitlines():
        pts = dur = None
        key = False
        for field in line.split("|"):
            if "=" not in field:
                continue
            k, v = field.split("=", 1)
            if k == "pts_time":
                pts = float(v)
            elif k == "duration_time":
                dur = float(v)
            elif k == "flags":
                key = "K" in v
        if pts is None:
            continue
        frames.append((int(round(pts * 1e6)), int(round((dur or 0.0) * 1e6)), key))
    frames.sort()
    if frames and frames[-1][1] <= 0:
        med = frames[-2][1] if len(frames) >= 2 else 0
        frames[-1] = (frames[-1][0], med or 16_667, frames[-1][2])
    return frames


def write_index(path: str, frames: list[tuple[int, int, bool]]) -> None:
    with open(path, "wb") as f:
        f.write(IDX_HEADER.pack(IDX_MAGIC, 1, 0, len(frames)))
        for pts, dur, key in frames:
            f.write(IDX_REC.pack(pts, dur, 1 if key else 0, 0))


# --------------------------------------------------------------------------
# 音频采集（P4）
# --------------------------------------------------------------------------


def resolve_audio_tracks(mode: str, system_device: str | None,
                         mic_device: str | None, ffmpeg: str) -> list[tuple[str, str]]:
    """把 --audio / --*-device 解析成 [(kind, device)]。

    auto 的语义：有设备就按启发式选一轨或两轨，没设备就静默跳过（不能因为
    这台机器没有麦克风就让视频也录不成——本机就是这种环境）。
    """
    if mode == "none":
        return []
    devices = audio.list_devices(ffmpeg)
    if not devices:
        if mode in ("system", "mic", "both"):
            print("音频: 未发现 dshow 录音设备（系统声音需要“立体声混音”或虚拟声卡）",
                  file=sys.stderr)
        else:
            print("音频: 未发现录音设备，本次只录视频")
        return []

    defaults = audio.pick_defaults(devices)
    out: list[tuple[str, str]] = []

    if mode in ("system", "both", "auto"):
        dev = system_device or defaults["system"]
        if dev:
            out.append(("system", dev))
        elif mode == "system":
            print("音频: 没有可用的系统声音设备（需要“立体声混音”或虚拟声卡），已跳过",
                  file=sys.stderr)

    if mode in ("mic", "both", "auto"):
        dev = mic_device or defaults["mic"]
        if dev:
            out.append(("mic", dev))
        elif mode == "mic":
            print("音频: 没有可用的麦克风设备，已跳过", file=sys.stderr)

    # 同一设备录两轨既浪费又在独占模式下会失败：只保留第一轨
    seen: set[str] = set()
    uniq = []
    for kind, dev in out:
        if dev in seen:
            print(f"音频: {audio.label(kind)}与前一轨是同一设备（{dev}），已忽略",
                  file=sys.stderr)
            continue
        seen.add(dev)
        uniq.append((kind, dev))
    if uniq:
        print("音频设备: " + "；".join(f"{audio.label(k)}={d}" for k, d in uniq))
    return uniq


class AudioCapture:
    """一条音轨：后台 ffmpeg 进程 + 首包到达时刻（t0 锚点）。

    首包时刻用 -progress 的 out_time_us 触发，粒度 20ms（见 audio.capture_cmd）。
    这只是"第一个采样被写出的墙钟"，不含声卡自身的 ADC 缓冲延迟；需要更精确时
    用设置里的 offsetMs 手动微调。
    """

    def __init__(self, kind: str, device: str, path: str, ffmpeg: str):
        self.kind = kind
        self.device = device
        self.path = path
        self.ffmpeg = ffmpeg
        self.proc: subprocess.Popen | None = None
        self.start_us = 0
        self.t0_us: int | None = None
        self.error = ""
        self._ready = threading.Event()

    def start(self) -> None:
        """只启动进程，不等待首包：设备打开慢时不能拖住光标采样。"""
        self.start_us = now_us()
        self.proc = subprocess.Popen(
            audio.capture_cmd(self.device, self.path, self.ffmpeg),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, creationflags=_NO_WINDOW,
        )
        threading.Thread(target=self._read_progress, name=f"audio-{self.kind}",
                         daemon=True).start()

    def wait_ready(self, timeout: float = 3.0) -> bool:
        """设备打不开时 ffmpeg 会立刻退出；超时还拿不到首包就按"慢设备"兜底。"""
        self._ready.wait(timeout)
        if self.proc.poll() is not None:
            self.error = self._read_err() or f"ffmpeg 退出码 {self.proc.returncode}"
            print(f"音频: {audio.label(self.kind)} 打开失败：{self.error.splitlines()[-1]}",
                  file=sys.stderr)
            return False
        if self.t0_us is None:
            self.t0_us = self.start_us
            print(f"音频: {audio.label(self.kind)} 未收到首包，t0 按进程启动时刻粗估",
                  file=sys.stderr)
        return True

    def _read_progress(self) -> None:
        try:
            assert self.proc is not None and self.proc.stdout is not None
            for raw in self.proc.stdout:
                if self.t0_us is not None:
                    continue
                line = raw.decode("ascii", "replace").strip()
                if line.startswith("out_time_us="):
                    try:
                        if int(line.split("=", 1)[1]) > 0:
                            self.t0_us = now_us()
                    except ValueError:
                        pass
        finally:
            self._ready.set()

    def _read_err(self) -> str:
        try:
            assert self.proc is not None and self.proc.stderr is not None
            return self.proc.stderr.read().decode("utf-8", "replace").strip()
        except Exception:
            return ""

    def stop(self) -> None:
        if not self.proc:
            return
        if self.proc.poll() is None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.write(b"q")
                    self.proc.stdin.flush()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        err = self._read_err()
        if err and not self.error:
            self.error = err.splitlines()[-1]


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def main() -> int:
    # stdout 被 jobs.py 用管道接走，默认块缓冲会把"编码器探测/首帧"这些进度
    # 攒到进程退出才吐出来（界面上就是录制中一直没日志，失败时也看不出卡在哪）。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True, errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="P0 录制器（Python 参考实现）")
    ap.add_argument("-o", "--out", default="recording.ssproj")
    ap.add_argument("-d", "--display", type=int, default=0)
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("-t", "--seconds", type=float, default=None)
    ap.add_argument("-e", "--encoder", default="auto",
                    choices=["auto"] + list(ENCODERS),
                    help="auto = 启动时探测（NVIDIA→hevc_nvenc, AMD→hevc_amf）")
    ap.add_argument("--qp", type=int, default=18, help="量化值，越小越接近无损")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    ap.add_argument("--no-events", action="store_true")
    ap.add_argument("--audio", default="auto",
                    choices=["auto", "none", "system", "mic", "both"],
                    help="auto = 有设备就录（本机无设备时自动跳过）")
    ap.add_argument("--system-device", default=None,
                    help="dshow 录音设备名；缺省按名字猜“立体声混音/虚拟声卡”")
    ap.add_argument("--mic-device", default=None, help="dshow 麦克风设备名")
    args = ap.parse_args()

    enable_dpi_awareness()
    try:
        winmm.timeBeginPeriod(1)  # 默认 15.6ms 粒度会让 125Hz 采样失真
    except Exception:
        pass

    screen = virtual_screen()
    rid = f"r{int(time.time())}"
    root = args.out
    media = os.path.join(root, "media", rid)
    for d in (media, os.path.join(root, "thumbnails"), os.path.join(root, "cache", "proxy")):
        os.makedirs(d, exist_ok=True)

    video = os.path.join(media, "video.mkv")
    enc = args.encoder
    if enc == "auto":
        enc = encoders.select(ffmpeg=args.ffmpeg, mode="capture")
    cmd = [args.ffmpeg] + build_args(video, args.display, args.fps, enc,
                                     args.seconds, qp=args.qp)
    print("采集: display:%d" % args.display)
    print("编码: %s (%s)  fps=%d  qp=%d" % (enc, encoders.label(enc), args.fps, args.qp))
    print("开始录制…… (%s)" % ("%g 秒后停止" % args.seconds if args.seconds else "按回车停止"))

    t_start = time.perf_counter()
    # 事件时钟与视频时间轴之间的锚点：video_pts_us = event_t_us - videoT0Us
    capture_start_us = now_us()
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        bufsize=0, creationflags=_NO_WINDOW,
    )

    # 读 -progress 输出，抓第一帧到达的墙钟时刻
    video_t0_box: list[int | None] = [None]

    def read_progress(stream) -> None:
        for raw in stream:
            line = raw.decode("ascii", "replace").strip()
            if video_t0_box[0] is None and line.startswith("frame="):
                try:
                    if int(line.split("=", 1)[1]) >= 1:
                        video_t0_box[0] = now_us()
                except ValueError:
                    pass
            # 不 break：必须持续排空，否则 ffmpeg 写管道阻塞

    prog_thread = threading.Thread(
        target=read_progress, args=(proc.stdout,), name="progress", daemon=True
    )
    prog_thread.start()

    # 音频进程与视频并行启动。谁先出第一帧不确定，所以每条音轨单独记 t0 锚点，
    # 渲染时按 (audioT0 - videoT0) 补静音或掐头，而不是假设"同时启动 = 同时开始"。
    # 先只 start，不阻塞等待：光标采样必须在视频首帧之前就开始。
    audio_caps: list[AudioCapture] = []
    for kind, device in resolve_audio_tracks(args.audio, args.system_device,
                                             args.mic_device, args.ffmpeg):
        cap = AudioCapture(kind, device, os.path.join(media, f"audio-{kind}.flac"),
                           args.ffmpeg)
        cap.start()
        audio_caps.append(cap)

    sink: EventSink | None = None
    samplers: list[Sampler] = []
    if not args.no_events:
        sink = EventSink(os.path.join(media, "events.bin"), screen)
        samplers.append(Sampler(125, sink.cursor, "cursor"))

        prev = [False] * len(BUTTON_VKS)

        def poll_buttons() -> None:
            x, y, _h, _v = sample_cursor()
            t = now_us()
            for i, (btn, vk) in enumerate(BUTTON_VKS):
                d = key_down(vk)
                if d != prev[i]:
                    prev[i] = d
                    sink.button(t, btn, d, x, y)

        samplers.append(Sampler(60, poll_buttons, "buttons"))
        for s in samplers:
            s.start()

    # 采样线程已经在跑，这里才等音频首包（最多 3 秒）；失败的轨直接丢掉，
    # 连同可能的半截文件——渲染端只认 project.json 里的 tracks 列表。
    alive: list[AudioCapture] = []
    for cap in audio_caps:
        if cap.wait_ready(3.0):
            alive.append(cap)
        elif os.path.exists(cap.path):
            try:
                os.remove(cap.path)
            except OSError:
                pass
    audio_caps = alive

    if args.seconds:
        # 以首帧到达时刻为原点计时：进程启动还差着 ~1-2s 的冷启动
        while proc.poll() is None:
            origin = video_t0_box[0]
            if origin is None:
                time.sleep(0.05)
                continue
            if (now_us() - origin) >= args.seconds * 1e6:
                break
            time.sleep(0.02)
    else:
        try:
            sys.stdin.readline()
        except Exception:
            pass

    if proc.poll() is None:
        try:
            proc.stdin.write(b"q")
            proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    err = proc.stderr.read().decode("utf-8", "replace").strip()
    if err:
        print("ffmpeg: " + err.splitlines()[-1], file=sys.stderr)

    for s in samplers:
        s.stop()
    for cap in audio_caps:
        cap.stop()
    if sink:
        sink.close()

    if not os.path.exists(video) or os.path.getsize(video) == 0:
        print("失败: 没有生成视频", file=sys.stderr)
        return 1

    frames = probe_frame_index(video, args.ffprobe)
    idx_path = os.path.join(media, "frames.idx")
    write_index(idx_path, frames)
    dur_us = (frames[-1][0] + frames[-1][1] - frames[0][0]) if frames else 0

    ev_count = 0
    ev_path = os.path.join(media, "events.bin")
    if sink and os.path.exists(ev_path):
        ev_count = (os.path.getsize(ev_path) - EV_HEADER.size) // EV_REC.size

    # 音频元数据：每条轨记自己的 t0 锚点、实测时长、采样规格。
    # 渲染端只认 t0Us 与 videoT0Us 的差值，不关心采集进程谁先启动。
    audio_tracks: list[dict] = []
    for cap in audio_caps:
        if not os.path.exists(cap.path) or os.path.getsize(cap.path) == 0:
            continue
        info = audio.probe(cap.path, args.ffprobe)
        if (info.get("durationUs") or 0) < 100_000:
            print(f"音频: {audio.label(cap.kind)} 实际时长不足 100ms，已丢弃", file=sys.stderr)
            continue
        audio_tracks.append({
            "kind": cap.kind,
            "device": cap.device,
            "file": f"media/{rid}/{os.path.basename(cap.path)}",
            "t0Us": cap.t0_us,
            "startUs": cap.start_us,
            "durationUs": info.get("durationUs", 0),
            "sampleRate": info.get("sampleRate", 0),
            "channels": info.get("channels", 0),
            "sizeBytes": os.path.getsize(cap.path),
        })

    proj = {
        "schemaVersion": 1,
        "createdUnix": int(time.time()),
        "recordings": [{
            "id": rid,
            "source": {
                "kind": "display",
                "label": f"display:{args.display}",
                "virtualScreen": {"x": screen[0], "y": screen[1], "w": screen[2], "h": screen[3]},
                "dpr": 1.0,
            },
            "encoder": enc,
            "clock": "qpc",
            "captureStartUs": capture_start_us,
            "videoT0Us": video_t0_box[0],
            "eventsT0Us": sink.t0 if sink else None,
            "frameCount": len(frames),
            "durationUs": dur_us,
            "eventCount": ev_count,
            "audio": {"tracks": audio_tracks},
            "media": {
                "video": f"media/{rid}/video.mkv",
                "index": f"media/{rid}/frames.idx",
                "events": f"media/{rid}/events.bin",
            },
        }],
        "settings": {
            "padding": 96,
            "radius": 24,
            "background": {"kind": "gradient", "from": "#1a1a2e", "to": "#0f3460", "blur": 32},
            "shadow": {"opacity": 0.35, "blur": 48, "y": 24},
            "cursor": {"style": "auto", "smooth": True, "clickPulse": True},
            "motionBlur": False,
            "audio": {
                "system": {"volume": 0.8, "muted": False},
                "mic": {"volume": 1.0, "muted": False, "denoise": True,
                        "offsetMs": 0, "rnnoiseModel": ""},
            },
        },
    }
    with open(os.path.join(root, "project.json"), "w", encoding="utf-8") as f:
        json.dump(proj, f, ensure_ascii=False, indent=2)

    size = os.path.getsize(video)
    print()
    if video_t0_box[0]:
        print("  启动延迟 %.0f ms（进程启动 → 首帧到达）"
              % ((video_t0_box[0] - capture_start_us) / 1000.0))
    else:
        print("  警告: 未捕获到 -progress 首帧，videoT0Us 为空，对齐只能粗估")
    print("完成 → %s" % os.path.abspath(root))
    print("  视频   %s  (%.1f MiB)" % (video, size / 1048576))
    print("  帧数   %d  (%.2f s, %.2f fps 实际)"
          % (len(frames), dur_us / 1e6, len(frames) / max(dur_us / 1e6, 1e-6)))
    print("  事件   %d 条（%d 字节）" % (ev_count, os.path.getsize(ev_path) if ev_count else 0))
    if audio_tracks:
        for tr in audio_tracks:
            print("  音频   %-4s %s  %.2fs  %d Hz/%dch  t0 %+.0f ms"
                  % (tr["kind"], os.path.basename(tr["file"]), tr["durationUs"] / 1e6,
                     tr["sampleRate"], tr["channels"],
                     (tr["t0Us"] - video_t0_box[0]) / 1000.0 if video_t0_box[0] else 0.0))
    else:
        print("  音频   无")
    try:
        winmm.timeEndPeriod(1)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
