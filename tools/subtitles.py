#!/usr/bin/env python3
"""subtitles —— 字幕数据、绘制、SRT 互转。

为什么不用 ffmpeg 的 `ass` 滤镜烧字幕：
  1. 预览必须和成片一致。P6 的编辑器预览是在 PIL 画布上实时合成的，
     字幕若只在编码端由 libass 烧，预览里根本看不到。
  2. 我们的画布是「圆角内容区 + 背景」，字幕要落在内容区内并被圆角裁掉，
     交给 libass 就得额外算坐标系，反而更麻烦。
所以用 PIL 直接画：预览与导出走同一份代码，天然一致。

为什么不做 whisper 自动转录：ffmpeg 虽然编进了 `--enable-whisper`，
但 ggml 模型在本机拿不到（HuggingFace 与镜像均被代理返 401，
whisper.cpp 的 GitHub release 里 0 个 assets）。字幕数据格式按 SRT 设计，
将来模型到位时直接把转录结果灌进来即可。
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

DEFAULT_STYLE = {
    "fontSize": 46,          # 相对 1080p 的高度基准，渲染时按内容区高度缩放
    "color": "#ffffff",
    "outline": 3,
    "outlineColor": "#000000",
    "position": "bottom",    # bottom | center | top
    "marginV": 64,           # 相对 1080p
    "lineSpacing": 1.22,
    "maxWidthPct": 0.86,     # 单行最大宽度占内容区比例
}

_FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc",     # 微软雅黑
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",   # 黑体
    "C:/Windows/Fonts/simsun.ttc",   # 宋体
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
]


def find_font() -> str | None:
    for p in _FONT_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def _hex_to_rgb(v, fallback=(255, 255, 255)):
    if not isinstance(v, str):
        return fallback
    s = v.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return fallback
    try:
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return fallback


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------

def default_doc() -> dict:
    return {"version": 1, "style": dict(DEFAULT_STYLE), "cues": []}


def normalize(doc) -> dict:
    """把外部输入洗成合法结构，坏数据不抛异常、静默丢弃。"""
    out = default_doc()
    if not isinstance(doc, dict):
        return out
    style = doc.get("style")
    if isinstance(style, dict):
        for k, dv in DEFAULT_STYLE.items():
            v = style.get(k, dv)
            if isinstance(dv, (int, float)) and not isinstance(dv, bool):
                try:
                    v = type(dv)(v)
                except (TypeError, ValueError):
                    v = dv
            elif isinstance(dv, str):
                v = str(v) if v is not None else dv
            out["style"][k] = v
        if out["style"]["position"] not in ("bottom", "center", "top"):
            out["style"]["position"] = "bottom"
    cues = []
    for c in doc.get("cues") or []:
        if not isinstance(c, dict):
            continue
        try:
            s = float(c.get("start", 0.0))
            e = float(c.get("end", s + 1.0))
        except (TypeError, ValueError):
            continue
        text = str(c.get("text") or "").strip()
        if not text or e <= s:
            continue
        cues.append({"start": round(max(0.0, s), 3),
                     "end": round(max(s + 0.05, e), 3),
                     "text": text})
    cues.sort(key=lambda c: c["start"])
    out["cues"] = cues
    return out


def load(path: str | os.PathLike) -> dict:
    p = Path(path)
    if not p.exists():
        return default_doc()
    try:
        return normalize(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return default_doc()


def save(path: str | os.PathLike, doc: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 不能用 with_suffix(".json.tmp")：Python 只接受单点后缀，会抛 ValueError
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(normalize(doc), ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, p)


# ---------------------------------------------------------------------------
# SRT
# ---------------------------------------------------------------------------

_SRT_TIME = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")


def _srt_sec(h, m, s, ms) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0


def parse_srt(text: str) -> list[dict]:
    cues: list[dict] = []
    blocks = re.split(r"\n\s*\n", (text or "").replace("\r\n", "\n").replace("\r", "\n"))
    for block in blocks:
        lines = [l for l in block.split("\n") if l.strip()]
        if not lines:
            continue
        idx = 0
        if lines[0].strip().isdigit() and len(lines) > 1:
            idx = 1
        m = _SRT_TIME.search(lines[idx])
        if not m:
            continue
        start = _srt_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        end = _srt_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        body = "\n".join(lines[idx + 1:]).strip()
        body = re.sub(r"<[^>]+>", "", body)          # 去掉 <i> 之类的标签
        if body and end > start:
            cues.append({"start": round(start, 3), "end": round(end, 3), "text": body})
    cues.sort(key=lambda c: c["start"])
    return cues


def _fmt_srt_time(t: float) -> str:
    t = max(0.0, float(t))
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms >= 1000:
        ms = 999
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(cues: list[dict]) -> str:
    out = []
    for i, c in enumerate(cues, 1):
        out.append(str(i))
        out.append(f"{_fmt_srt_time(c['start'])} --> {_fmt_srt_time(c['end'])}")
        out.append(c["text"])
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 绘制
# ---------------------------------------------------------------------------

class Renderer:
    """把当前时刻的字幕画到内容区图层上。

    缓存策略：同一段文字 + 同一套尺寸只排版一次，之后复用 RGBA 图层，
    每帧只做一次 paste。滚动时间轴时不会反复 reflow。
    """

    def __init__(self, doc: dict, content_w: int, content_h: int,
                 font_path: str | None = None):
        self.doc = normalize(doc)
        self.style = self.doc["style"]
        self.cw, self.ch = max(1, int(content_w)), max(1, int(content_h))
        self.font_path = font_path or find_font()
        self._lock = threading.Lock()
        self._cache: dict[tuple, tuple[Image.Image, int, int]] = {}
        self._frames_cache: dict[int, tuple[list[dict], int]] = {}
        self.scale = self.ch / 1080.0
        self.font_size = max(10, int(round(self.style["fontSize"] * self.scale)))
        self.outline = max(0, int(round(self.style["outline"] * self.scale)))
        self.margin_v = int(round(self.style["marginV"] * self.scale))
        self.max_w = int(self.cw * float(self.style["maxWidthPct"]))
        self._font: ImageFont.FreeTypeFont | None = None
        if self.font_path:
            try:
                self._font = ImageFont.truetype(self.font_path, self.font_size)
            except Exception:
                self._font = None

    # -- 排版 ---------------------------------------------------------

    def _wrap(self, text: str) -> list[str]:
        """按内容区宽度做中英混排换行：中文按字切，英文按词切。"""
        if not self._font:
            return text.split("\n")
        limit = self.max_w
        out: list[str] = []
        for raw in text.split("\n"):
            line = ""
            token = ""
            for ch in raw:
                token += ch
                # 英文单词不拆：遇到空格/标点或中文时才断
                if ch.isascii() and ch not in " ,.;:!?)]}，。；：！？、":
                    continue
                cand = line + token
                if self._font.getlength(cand) <= limit or not line:
                    line = cand
                    token = ""
                else:
                    out.append(line.rstrip())
                    line = token.lstrip()
                    token = ""
            if token:
                if line and self._font.getlength(line + token) > limit:
                    out.append(line.rstrip())
                    line = token
                else:
                    line += token
            out.append(line.rstrip())
        return [l for l in out if l] or [""]

    def layer(self, text: str) -> tuple[Image.Image, int, int]:
        key = (text, self.font_size, self.outline)
        with self._lock:
            hit = self._cache.get(key)
        if hit:
            return hit

        lines = self._wrap(text)
        lh = int(round(self.font_size * float(self.style["lineSpacing"])))
        w = 0
        if self._font:
            w = max(int(self._font.getlength(l)) for l in lines)
        h = lh * len(lines)
        pad = self.outline + 4
        img = Image.new("RGBA", (max(1, w + pad * 2), max(1, h + pad * 2)), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        fill = _hex_to_rgb(self.style["color"]) + (255,)
        stroke = _hex_to_rgb(self.style["outlineColor"]) + (255,)
        for i, line in enumerate(lines):
            y = pad + i * lh
            if self._font:
                d.text((pad, y), line, font=self._font, fill=fill,
                       stroke_width=self.outline, stroke_fill=stroke)
            else:
                d.text((pad, y), line, fill=fill)
        res = (img, pad, lh)
        with self._lock:
            if len(self._cache) > 240:      # 防止长时间编辑把内存吃满
                self._cache.clear()
            self._cache[key] = res
        return res

    # -- 时间查询 -----------------------------------------------------

    def _active(self, t: float) -> list[dict]:
        idx = int(t * 1000)
        with self._lock:
            hit = self._frames_cache.get(idx)
        if hit is not None:
            return hit[0]
        act = [c for c in self.doc["cues"] if c["start"] <= t < c["end"]]
        with self._lock:
            if len(self._frames_cache) > 4000:
                self._frames_cache.clear()
            self._frames_cache[idx] = (act, 0)
        return act

    # -- 绘制 ---------------------------------------------------------

    def draw(self, content: Image.Image, t: float) -> int:
        """在内容区图层上画字幕。返回画了几条。"""
        cues = self._active(t)
        if not cues:
            return 0
        text = "\n".join(c["text"] for c in cues)
        img, pad, lh = self.layer(text)
        x = (self.cw - img.width) // 2
        pos = self.style["position"]
        if pos == "top":
            y = self.margin_v - pad
        elif pos == "center":
            y = (self.ch - img.height) // 2
        else:
            y = self.ch - self.margin_v - img.height + pad
        y = max(int(y), 0)
        # RGB 目标用图层 alpha 作 mask，不会把透明区域涂黑
        content.paste(img, (int(x), int(y)), img)
        return len(cues)

    def has_cues(self) -> bool:
        return bool(self.doc["cues"])
