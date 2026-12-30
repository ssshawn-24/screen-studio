#!/usr/bin/env python3
"""editor —— 编辑态：设置写回 project.json，焦点框写回 zoom.json，带 undo/redo。

三条设计决定：

1. **改参数 = 改文件**。UI 上的 padding/radius/背景色不止是"这一次渲染的 CLI 参数"，
   否则刷新页面就丢。它们直接落进 `project.json.settings`，`render.py` 本来就优先读
   这里作为缺省值，所以界面状态、渲染参数、磁盘内容永远是同一份。
2. **焦点框只改 `segments`，`frames` 一律重算**。`frames` 是弹簧平滑后的逐帧查表结果，
   是派生物；手工拖动后重新跑一遍 `spring_track + sample_track`（2400 步/10s，微秒级）
   才能保证"手改的中心点"和渲染出的运动一样平滑，且不会出现两份真相。
3. **undo/redo 用整体快照**。一份快照只有 settings(几个标量) + segments(通常 1~8 项)，
   序列化后不到 1 KB，深度拷贝的代价可以忽略；换来的是任何编辑都天然可撤销，
   不用为每种操作写逆操作。

写入一律 `os.replace` 原子替换：渲染进程随时可能在读这两个文件。
"""

from __future__ import annotations

import copy
import json
import math
import os
import sys
import threading
from pathlib import Path

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:           # autozoom 与 render 同目录，直接复用其算法
    sys.path.insert(0, str(TOOLS))

import autozoom  # noqa: E402
import cursorfx  # noqa: E402

MAX_HISTORY = 64
MIN_SCALE = 1.0
MIN_SEG, MAX_SEG = 0.2, 600.0            # 单段时长的合理区间（秒）
DEFAULT_NEW_SCALE = 1.8


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _hex(v, fallback: str) -> str:
    s = str(v or "").strip()
    if len(s) == 7 and s[0] == "#":
        try:
            int(s[1:], 16)
            return s.lower()
        except ValueError:
            pass
    return fallback


def _aspect_str(a) -> str:
    """[4, 3] -> '4:3'；None/空 -> ''（跟随录制分辨率）。"""
    if not a:
        return ""
    return f"{a[0]:g}:{a[1]:g}"


def _write_json(path: Path, obj, indent: int | None) -> None:
    """indent=None 写紧凑格式（zoom.json 的 frames 有几百项，缩进会让文件大 3 倍）。"""
    text = json.dumps(obj, ensure_ascii=False, indent=indent,
                      separators=None if indent else (",", ":"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    os.replace(tmp, path)


# 音轨参数缺省值。与 ssr_capture.py 写入 project.json 的结构保持一致：
# 录制端先落一份，编辑端只做钳制与补全，渲染端（tools/audio.py）按 kind 取。
AUDIO_DEFAULTS = {
    "system": {"volume": 0.8, "muted": False},
    "mic": {"volume": 1.0, "muted": False, "denoise": True, "offsetMs": 0,
            "rnnoiseModel": ""},
}


def _motion_blur(v) -> tuple[bool, float]:
    """settings.motionBlur 两种写法都认：P3 占位的布尔、P5 的 {enabled,strength}。"""
    if isinstance(v, dict):
        try:
            s = float(v.get("strength", 0.5))
        except (TypeError, ValueError):
            s = 0.5
        return bool(v.get("enabled", False)), round(_clamp(s, 0.0, 1.0), 2)
    return bool(v), 0.5


def _audio_ui(src: dict | None) -> dict:
    src = src or {}
    out = {}
    for kind, d in AUDIO_DEFAULTS.items():
        cfg = src.get(kind) or {}
        try:
            vol = _clamp(float(cfg.get("volume", d["volume"])), 0.0, 2.0)
        except (TypeError, ValueError):
            vol = float(d["volume"])
        item = {"volume": round(vol, 2), "muted": bool(cfg.get("muted", d["muted"]))}
        if kind == "mic":
            item["denoise"] = bool(cfg.get("denoise", d["denoise"]))
            try:
                item["offsetMs"] = int(_clamp(int(cfg.get("offsetMs", 0)), -2000, 2000))
            except (TypeError, ValueError):
                item["offsetMs"] = 0
            item["rnnoiseModel"] = str(cfg.get("rnnoiseModel") or "")
        out[kind] = item
    return out


class Doc:
    """一份 .ssproj 的编辑态。所有方法都要求在 self.lock 内调用。"""

    def __init__(self, proj_dir: Path):
        self.dir = proj_dir
        self.lock = threading.RLock()
        self.pj_path = proj_dir / "project.json"
        self.zoom_path = proj_dir / "zoom.json"
        self._load()

    def _load(self) -> None:
        self.pj = json.loads(self.pj_path.read_text(encoding="utf-8"))
        rec = self.pj["recordings"][0]
        vs = rec["source"]["virtualScreen"]
        self.w, self.h = int(vs["w"]), int(vs["h"])
        self.duration = max(0.0, rec.get("durationUs", 0) / 1e6)

        # 取景比例是**用户设置**，落在 project.json settings.zoom.aspect；
        # 空 = 跟随录制分辨率。zoom.json 里的副本给渲染器用；命令行
        # （autozoom.py --aspect 9:16）只改 zoom.json，这里要认它，否则
        # 刷新一次页面就被编辑器按源比例覆写回去。
        raw = ((self.pj.get("settings") or {}).get("zoom") or {}).get("aspect")

        if self.zoom_path.exists():
            try:
                self.zoom = json.loads(self.zoom_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.zoom = {}
        else:
            self.zoom = {}
        if raw is None:
            zw, zh = autozoom.parse_aspect(self.zoom.get("aspect"))
            if zw and zh and abs(zw / zh - self.w / self.h) > 1e-3:
                raw = [zw, zh]
        aw, ah = autozoom.parse_aspect(raw)
        self.aspect = [aw, ah] if aw and ah else None
        self.fit_w, self.fit_h = autozoom.fit_size(self.w, self.h, aw, ah)
        self.max_scale = autozoom.max_scale_for(self.fit_w, self.fit_h)
        self.zoom.setdefault("fps", 60)
        self.zoom.setdefault("durationUs", int(self.duration * 1e6))
        self.zoom.setdefault("width", self.w)
        self.zoom.setdefault("height", self.h)
        self.zoom.setdefault("segments", [])
        self.zoom.setdefault("frames", [])
        # zoom.json 里可能记着与 project.json 不一致的分辨率（换过显示器），以项目为准
        self.zoom["width"], self.zoom["height"] = self.w, self.h
        self.segments: list[dict] = self.zoom["segments"]
        self._load_cursor(rec, vs)

        self._undo: list[dict] = []
        self._redo: list[dict] = []
        self._mt = self._mtimes()
        if not self.zoom["frames"]:
            # 没有 zoom.json 也能编辑：先按"全画面不缩放"生成一帧表
            self._rebuild_frames()

    def _load_cursor(self, rec: dict, vs: dict) -> None:
        """从 events.bin 读出预览用光标轨迹与点击事件，供前端在原始画面上实时叠画。"""
        fps = int(self.zoom.get("fps") or 60)
        self._cursor_fps = fps
        self._cursor_track: list = []
        self._cursor_clicks: list = []
        ev_rel = (rec.get("media") or {}).get("events") or ""
        if not ev_rel:
            return
        ev_path = self.dir / ev_rel
        if not ev_path.is_file():
            return
        try:
            vt0 = rec.get("videoT0Us") or rec.get("captureStartUs") or 0
            dur = max(self.duration, (self.zoom.get("durationUs") or 0) / 1e6)
            if dur <= 0:
                return
            track, clicks = cursorfx.load_track(
                str(ev_path), vt0, dur, fps,
                (int(vs.get("x", 0)), int(vs.get("y", 0))), self.w, self.h,
            )
            self._cursor_track = [
                [round(c[0], 1), round(c[1], 1), 1 if c[2] else 0] if c else None
                for c in track
            ]
            self._cursor_clicks = [
                [round(ct, 3), round(cx, 1), round(cy, 1)]
                for (ct, cx, cy) in clicks
            ]
        except Exception:                           # noqa: BLE001
            self._cursor_track = []
            self._cursor_clicks = []

    # -- 快照 --------------------------------------------------------------

    def _snap(self) -> dict:
        return {
            "settings": copy.deepcopy(self.pj.get("settings", {})),
            "segments": copy.deepcopy(self.segments),
            "aspect": copy.deepcopy(self.aspect),
        }

    def _push(self) -> None:
        self._undo.append(self._snap())
        if len(self._undo) > MAX_HISTORY:
            del self._undo[0]
        self._redo.clear()

    def _restore(self, snap: dict) -> None:
        self.pj["settings"] = copy.deepcopy(snap["settings"])
        self.segments = copy.deepcopy(snap["segments"])
        # 同步恢复取景比例与派生几何：否则撤销“换比例”后 frames/zoom.json 会沿用旧 fit
        if "aspect" in snap:
            raw = snap["aspect"]
        else:
            raw = ((self.pj.get("settings") or {}).get("zoom") or {}).get("aspect")
        aw, ah = autozoom.parse_aspect(raw)
        self.aspect = [aw, ah] if aw and ah else None
        self.fit_w, self.fit_h = autozoom.fit_size(self.w, self.h, aw, ah)
        self.max_scale = autozoom.max_scale_for(self.fit_w, self.fit_h)
        self._persist()

    # -- 派生 --------------------------------------------------------------

    def _rebuild_frames(self) -> None:
        """segments -> 240Hz 弹簧积分 -> 逐帧 viewport 查表。"""
        fps = int(self.zoom.get("fps") or 60)
        if self.duration <= 0:
            frames = []
        else:
            track = autozoom.spring_track(self.segments, self.duration,
                                          self.w, self.h, self.fit_w, self.fit_h)
            frames = autozoom.sample_track(track, self.duration, fps)
        self.zoom.update({
            "fps": fps,
            "durationUs": int(self.duration * 1e6),
            "width": self.w,
            "height": self.h,
            # 取景比例写成用户选的那个比值；跟随录制时就是源画面比例
            "aspect": list(self.aspect) if self.aspect else [self.w, self.h],
            "segments": self.segments,
            "frames": frames,
        })

    def _persist(self) -> None:
        self._rebuild_frames()
        _write_json(self.pj_path, self.pj, indent=2)
        _write_json(self.zoom_path, self.zoom, indent=None)
        self._mt = self._mtimes()

    # -- 外部改动 ----------------------------------------------------------

    def _mtimes(self) -> tuple:
        def mt(p: Path) -> int:
            try:
                return p.stat().st_mtime_ns
            except OSError:
                return 0
        return (mt(self.pj_path), mt(self.zoom_path))

    def externally_changed(self) -> bool:
        """autozoom.py / render.py 之类的命令行工具可能在服务活着时改了这两个文件。"""
        return self._mtimes() != self._mt

    def reload(self) -> None:
        """按磁盘内容重建编辑态（autozoom 之后必须这样做，它是新的基线）。"""
        self._load()

    # -- 读 ----------------------------------------------------------------

    def ui_settings(self) -> dict:
        s = self.pj.get("settings", {})
        bg = s.get("background", {}) or {}
        mb_on, mb_strength = _motion_blur(s.get("motionBlur"))
        return {
            "padding": int(s.get("padding", 96)),
            "radius": int(s.get("radius", 24)),
            "bgFrom": _hex(bg.get("from"), "#1a1a2e"),
            "bgTo": _hex(bg.get("to"), "#0f3460"),
            "canvas": str(s.get("canvas") or ""),
            "aspect": _aspect_str(self.aspect),
            "motionBlur": mb_on,
            "blurStrength": mb_strength,
            "audio": _audio_ui(s.get("audio")),
        }

    def frame_geom(self) -> tuple[list[int], list[int]]:
        """(画布 [w,h], 内容区 [w,h,ox,oy])：取景比例排版，供界面直接显示。"""
        s = self.pj.get("settings", {}) or {}
        pad = int(_clamp(int(s.get("padding", 96)), 0, 400))
        canvas = str(s.get("canvas") or "")
        if canvas:
            try:
                cw, ch = (int(v) for v in canvas.lower().split("x"))
            except ValueError:
                cw, ch = autozoom.canvas_size(self.w, self.h, self.fit_w, self.fit_h)
        else:
            cw, ch = autozoom.canvas_size(self.w, self.h, self.fit_w, self.fit_h)
        rect = autozoom.content_rect(cw, ch, self.fit_w / self.fit_h, pad)
        return [cw, ch], [int(v) for v in rect]

    def state(self, with_frames: bool = True) -> dict:
        zoom = self.zoom
        if not with_frames:
            zoom = {k: v for k, v in zoom.items() if k != "frames"}
        rec = self.pj["recordings"][0]
        tracks = ((rec.get("audio") or {}).get("tracks") or [])
        canvas, content = self.frame_geom()
        return {
            "settings": self.ui_settings(),
            "segments": self.segments,
            "zoom": zoom,
            "cursor": {
                "fps": self._cursor_fps,
                "track": self._cursor_track if with_frames else [],
                "clicks": self._cursor_clicks,
            },
            "durationUs": int(self.duration * 1e6),
            "width": self.w,
            "height": self.h,
            # 取景相关的派生量都由后端算好，前端不要再自己推一套（两套算法必然漂移）
            "aspect": _aspect_str(self.aspect),
            "fitW": round(self.fit_w, 3),
            "fitH": round(self.fit_h, 3),
            "minScale": MIN_SCALE,
            "maxScale": round(self.max_scale, 4),
            "canvas": canvas,
            "content": content,
            "audioTracks": [{
                "kind": t.get("kind", ""),
                "device": t.get("device", ""),
                "durationUs": int(t.get("durationUs", 0)),
                "sampleRate": int(t.get("sampleRate", 0)),
                "channels": int(t.get("channels", 0)),
                "file": t.get("file", ""),
            } for t in tracks],
            "canUndo": bool(self._undo),
            "canRedo": bool(self._redo),
            "historyDepth": len(self._undo),
        }

    # -- 写：设置 ----------------------------------------------------------

    def set_settings(self, patch: dict) -> bool:
        s = self.pj.setdefault("settings", {})
        bg = s.setdefault("background", {"kind": "gradient"})
        cur = self.ui_settings()

        # 音频是嵌套结构：按 kind 浅合并，未提交的字段保持原值
        audio_new = copy.deepcopy(cur["audio"])
        for kind, part in (patch.get("audio") or {}).items():
            if kind in audio_new and isinstance(part, dict):
                audio_new[kind].update(part)
        audio_new = _audio_ui(audio_new)

        new = {
            "padding": int(_clamp(int(patch.get("padding", cur["padding"])), 0, 400)),
            "radius": int(_clamp(int(patch.get("radius", cur["radius"])), 0, 120)),
            "bgFrom": _hex(patch.get("bgFrom"), cur["bgFrom"]),
            "bgTo": _hex(patch.get("bgTo"), cur["bgTo"]),
            "canvas": str(patch.get("canvas", cur["canvas"]) or ""),
            "aspect": _aspect_str(autozoom.parse_aspect(patch.get("aspect", cur["aspect"]))),
            "motionBlur": bool(patch.get("motionBlur", cur["motionBlur"])),
            "blurStrength": round(_clamp(float(patch.get("blurStrength",
                                                        cur["blurStrength"])), 0.0, 1.0), 2),
            "audio": audio_new,
        }
        if new == cur:
            return False

        self._push()
        s["padding"] = new["padding"]
        s["radius"] = new["radius"]
        bg["kind"] = bg.get("kind", "gradient")
        bg["from"] = new["bgFrom"]
        bg["to"] = new["bgTo"]
        if new["canvas"]:
            s["canvas"] = new["canvas"]
        else:
            s.pop("canvas", None)
        if new["aspect"] != cur["aspect"]:
            self._set_aspect(new["aspect"])
        zoom_s = s.setdefault("zoom", {})
        if self.aspect:
            zoom_s["aspect"] = self.aspect
        else:
            s.pop("zoom", None)
        # motionBlur 落盘成对象：布尔形式是 P3 的占位，读的时候两种都认
        s["motionBlur"] = {"enabled": new["motionBlur"],
                           "strength": new["blurStrength"]}
        s["audio"] = new["audio"]
        self._persist()
        return True

    def _set_aspect(self, spec: str) -> None:
        """换取景比例：保持"看到的源图面积"不变，重新钳制所有段。

        用面积换算（scale ∝ 1/sqrt(fit_w*fit_h)）而不是宽度：换比例只该改
        窗口形状，不该顺带推近/拉远。面积法还能原路返回——4:3 → 9:16 → 4:3
        拖回来的倍率和一开始一致；按宽度换算会在竖屏里被 1.0 钳住，回不去。
        """
        aw, ah = autozoom.parse_aspect(spec)
        old_area = max(self.fit_w * self.fit_h, 1e-6)
        self.aspect = [aw, ah] if aw and ah else None
        self.fit_w, self.fit_h = autozoom.fit_size(self.w, self.h, aw, ah)
        self.max_scale = autozoom.max_scale_for(self.fit_w, self.fit_h)
        k = math.sqrt((self.fit_w * self.fit_h) / old_area)
        for seg in self.segments:
            ncx, ncy, nsc = self._normalize(seg["cx"], seg["cy"], seg["scale"] * k)
            seg.update({"cx": ncx, "cy": ncy, "scale": nsc})

    # -- 写：焦点框 --------------------------------------------------------

    def _seg_bounds(self, scale: float) -> tuple[float, float]:
        """视口半宽/半高：视口 = fit / scale，所以这里跟取景比例走。"""
        k = 2.0 * max(scale, 1e-6)
        return self.fit_w / k, self.fit_h / k

    def _normalize(self, cx: float, cy: float, scale: float) -> tuple[float, float, float]:
        """把中心点钳到"视口不越界"的范围内——与 render.py / spring_track 的钳制一致。"""
        scale = round(_clamp(float(scale), MIN_SCALE, self.max_scale), 4)
        half_w, half_h = self._seg_bounds(scale)
        cx = round(_clamp(float(cx), half_w, self.w - half_w), 2)
        cy = round(_clamp(float(cy), half_h, self.h - half_h), 2)
        return cx, cy, scale

    def move_segment(self, idx: int, cx=None, cy=None, scale=None,
                     t0=None, t1=None) -> bool:
        """改一段的中心/倍率，也可以只改起止时间（时间轴拖段边缘）。

        时间只允许在本段与邻居之间伸缩，不允许穿越邻居：否则段的顺序会变，
        前端持有的 index 立刻失效，撤销之后选中的也是另一个段。
        """
        if not (0 <= idx < len(self.segments)):
            return False
        seg = self.segments[idx]
        ncx, ncy, nsc = self._normalize(
            seg["cx"] if cx is None else cx,
            seg["cy"] if cy is None else cy,
            seg["scale"] if scale is None else scale,
        )
        lo = self.segments[idx - 1]["t1"] if idx > 0 else 0.0
        hi = self.segments[idx + 1]["t0"] if idx + 1 < len(self.segments) else self.duration
        nt0 = round(_clamp(float(seg["t0"] if t0 is None else t0),
                           lo, max(lo, hi - MIN_SEG)), 3)
        nt1 = round(_clamp(float(seg["t1"] if t1 is None else t1),
                           nt0 + MIN_SEG, max(nt0 + MIN_SEG, hi)), 3)
        if (ncx, ncy, nsc, nt0, nt1) == (seg["cx"], seg["cy"], seg["scale"],
                                         seg["t0"], seg["t1"]):
            return False
        self._push()
        seg.update({"cx": ncx, "cy": ncy, "scale": nsc, "t0": nt0, "t1": nt1})
        self._persist()
        return True

    def add_segment(self, t: float, cx: float, cy: float,
                    scale: float = DEFAULT_NEW_SCALE, span: float = 1.2) -> int:
        t = _clamp(float(t), 0.0, self.duration)
        span = _clamp(float(span), MIN_SEG, MAX_SEG)
        t0 = max(0.0, t - span * 0.4)
        t1 = min(self.duration, max(t0 + MIN_SEG, t + span * 0.6))
        ncx, ncy, nsc = self._normalize(cx, cy, min(scale, self.max_scale))
        seg = {"t0": round(t0, 3), "t1": round(t1, 3),
               "cx": ncx, "cy": ncy, "scale": nsc, "hits": 1, "manual": True}
        self._push()
        pos = len(self.segments)
        for i, s in enumerate(self.segments):
            if s["t0"] > seg["t0"]:
                pos = i
                break
        self.segments.insert(pos, seg)
        self._persist()
        return pos

    def delete_segment(self, idx: int) -> bool:
        if not (0 <= idx < len(self.segments)):
            return False
        self._push()
        del self.segments[idx]
        self._persist()
        return True

    # -- 撤销 --------------------------------------------------------------

    def undo(self) -> bool:
        if not self._undo:
            return False
        self._redo.append(self._snap())
        self._restore(self._undo.pop())
        return True

    def redo(self) -> bool:
        if not self._redo:
            return False
        self._undo.append(self._snap())
        self._restore(self._redo.pop())
        return True


class Editor:
    """按项目路径缓存 Doc，避免每次请求重读 project.json / zoom.json。"""

    def __init__(self) -> None:
        self._docs: dict[str, Doc] = {}
        self._lock = threading.Lock()

    def doc(self, proj_dir: Path) -> Doc:
        key = str(proj_dir.resolve())
        with self._lock:
            d = self._docs.get(key)
            if d is None:
                d = Doc(proj_dir)
                self._docs[key] = d
            elif d.externally_changed():
                # autozoom.py 之类的外部工具改了 zoom.json：重载并丢弃旧历史
                d.reload()
            return d

    def drop(self, proj_dir: Path) -> None:
        """项目被重新录制（同名目录换了内容）时丢掉缓存。"""
        with self._lock:
            self._docs.pop(str(proj_dir.resolve()), None)
