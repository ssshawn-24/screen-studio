#!/usr/bin/env python3
"""server —— 本地 HTTP 服务：静态页面 + JSON API + 支持 Range 的媒体流。

只用标准库（这台机器 pip 装不了任何东西）。视频要能在 <video> 里拖动进度条，
所以 /media/ 必须支持 Range 请求——http.server 默认不支持，这里手写。
"""

from __future__ import annotations

import json
import mimetypes
import os
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from editor import Editor
from jobs import Manager, REC_DIR, _list_projects

ROOT = Path(__file__).resolve().parent.parent
# 打包后 server 是冻结模块，__file__ 落在 _internal 根下，静态页却在 _internal/app/web。
# 两个候选都试，源码运行与打包运行都不用改代码。
RES = Path(getattr(sys, "_MEIPASS", ROOT))
WEB = next((p / "web" for p in (Path(__file__).resolve().parent, RES / "app")
            if (p / "web").is_dir()), Path(__file__).resolve().parent / "web")
# 代码/静态资源在 _internal（打包后），录制与成片放 exe 旁边：用户能找到，
# 也不用往安装目录里写（Program Files 下没有写权限）。
DATA_ROOT = (Path(sys.executable).resolve().parent
             if getattr(sys, "frozen", False) else ROOT)
if str(RES / "tools") not in sys.path:
    sys.path.insert(0, str(RES / "tools"))

import audio as audio_util  # noqa: E402
import subtitles as subtitles_util  # noqa: E402
from prompter import Prompter as _Prompter  # noqa: E402

MGR = Manager()
EDITOR = Editor()
PROMPTER = _Prompter()

# 桌面窗口控制钩子（由 desktop.py 注入）与全局热键录制参数
_WIN_HOOKS: dict = {"minimize": None, "restore": None}
_REC_PREFS: dict = {
    "display": 0, "fps": 60, "qp": 18, "encoder": "auto",
    "duration": None, "systemDevice": None, "micDevice": None,
    "autoMinimize": True,
}
_MINIMIZED_FOR_REC = False


def set_window_hooks(minimize=None, restore=None) -> None:
    _WIN_HOOKS["minimize"] = minimize
    _WIN_HOOKS["restore"] = restore


def minimize_window() -> bool:
    global _MINIMIZED_FOR_REC
    fn = _WIN_HOOKS.get("minimize")
    if fn:
        try:
            fn()
            _MINIMIZED_FOR_REC = True
            return True
        except Exception:                           # noqa: BLE001
            pass
    return False


def restore_window() -> bool:
    global _MINIMIZED_FOR_REC
    _MINIMIZED_FOR_REC = False
    fn = _WIN_HOOKS.get("restore")
    if fn:
        try:
            fn()
            return True
        except Exception:                           # noqa: BLE001
            pass
    return False


def _on_task_done(task) -> None:
    if task.kind == "record" and _MINIMIZED_FOR_REC:
        restore_window()


MGR.on_task_done = _on_task_done


class _GlobalHotkey:
    """Windows 全局热键（纯 ctypes RegisterHotKey，零第三方依赖）。

    顺位避开 AMD Adrenalin 的 Ctrl+Shift+R：优先注册 Alt+Shift+R，
    被占用时自动顺延 Ctrl+Shift+F9 / F9。按下即可在任意窗口里启停录制。
    """

    _CANDIDATES = (
        ("Alt+Shift+R", 0x0001 | 0x0004 | 0x4000, 0x52),      # MOD_ALT|MOD_SHIFT|NOREPEAT, 'R'
        ("Ctrl+Shift+F9", 0x0002 | 0x0004 | 0x4000, 0x78),    # VK_F9
        ("F9", 0x4000, 0x78),
    )

    def __init__(self) -> None:
        self.label: str = ""
        self._tid: int = 0
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._loop, name="hotkey", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        if sys.platform != "win32" or not self._tid:
            return
        try:
            import ctypes
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT
        except Exception:                           # noqa: BLE001
            pass
        if self._thread:
            self._thread.join(timeout=2.0)
        self._thread = None
        self._tid = 0
        self.label = ""

    def _trigger(self) -> None:
        if MGR.busy():
            if MGR.task and MGR.task.kind == "record":
                MGR.stop_record()
            return
        prefs = dict(_REC_PREFS)
        if prefs.get("autoMinimize"):
            minimize_window()
            time.sleep(0.25)
        try:
            MGR.start_record(
                display=int(prefs.get("display", 0)),
                fps=int(prefs.get("fps", 60)),
                qp=int(prefs.get("qp", 18)),
                encoder=prefs.get("encoder", "auto"),
                duration=float(prefs["duration"]) if prefs.get("duration") else None,
                system_device=prefs.get("systemDevice") or None,
                mic_device=prefs.get("micDevice") or None,
            )
        except Exception:                           # noqa: BLE001
            restore_window()

    def _loop(self) -> None:
        import ctypes
        from ctypes import c_int, c_long, c_uint, c_ulong, c_void_p, Structure

        class POINT(Structure):
            _fields_ = [("x", c_long), ("y", c_long)]

        class MSG(Structure):
            _fields_ = [
                ("hwnd", c_void_p), ("message", c_uint),
                ("wParam", c_void_p), ("lParam", c_void_p),
                ("time", c_ulong), ("pt", POINT),
            ]

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._tid = int(kernel32.GetCurrentThreadId())
        reg_id = 0
        for label, mods, vk in self._CANDIDATES:
            if user32.RegisterHotKey(None, 1, mods, vk):
                self.label = label
                reg_id = 1
                break
        self._ready.set()
        if not reg_id:
            self._tid = 0
            return
        msg = MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312:           # WM_HOTKEY
                    threading.Thread(target=self._trigger, daemon=True).start()
        finally:
            try:
                user32.UnregisterHotKey(None, reg_id)
            except Exception:                       # noqa: BLE001
                pass
            self._tid = 0


_HOTKEY = _GlobalHotkey()


def start_hotkey() -> str:
    _HOTKEY.start()
    return _HOTKEY.label


def stop_hotkey() -> None:
    _HOTKEY.stop()

# 设备枚举要起一个 ffmpeg（约 200ms），前端只在打开录制区时问一次，缓存 30s
_DEV_CACHE: dict = {"at": 0.0, "devices": []}


def _audio_devices() -> dict:
    now = time.time()
    if now - _DEV_CACHE["at"] > 30.0:
        _DEV_CACHE["devices"] = audio_util.list_devices()
        _DEV_CACHE["at"] = now
    devices = _DEV_CACHE["devices"]
    return {"devices": devices, "defaults": audio_util.pick_defaults(devices)}


def _proj_dir(rel: str) -> Path | None:
    """把 recordings/xxx.ssproj 之类的前端参数解析成一个合法的项目目录。"""
    if not rel or ".." in rel:
        return None
    p = (DATA_ROOT / rel).resolve()
    try:
        p.relative_to(DATA_ROOT.resolve())
    except ValueError:
        return None
    return p if (p / "project.json").is_file() else None


class Handler(BaseHTTPRequestHandler):
    server_version = "ScreenStudio/0.1"

    def log_message(self, fmt, *args):   # 静音访问日志
        pass

    # -- 工具 ------------------------------------------------------------

    def _write(self, data: bytes) -> None:
        # 关窗时前端还在轮询 /api/*，连接会被一起掐断。这是正常现象，
        # 不该在控制台刷一屏 ConnectionAbortedError。
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_json(self, obj, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write(data)

    def _send_bytes(self, data: bytes, ctype: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # 界面是单文件、改完就刷：不能让它被浏览器缓存，否则改了 UI 还看到旧页面
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self._write(data)

    def _404(self) -> None:
        self._send_json({"error": "not found", "path": self.path}, 404)

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # -- 静态 ------------------------------------------------------------

    def _static(self, rel: str) -> None:
        rel = posixpath.normpath("/" + rel).lstrip("/")
        path = (WEB / rel).resolve()
        if not str(path).startswith(str(WEB.resolve())) or not path.is_file():
            return self._404()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        self._send_bytes(path.read_bytes(), ctype)

    # -- 媒体（支持 Range）------------------------------------------------

    def _media(self, rel: str) -> None:
        rel = urllib.parse.unquote(rel)
        if ".." in rel:
            return self._404()
        path = (DATA_ROOT / rel).resolve()
        if not str(path).startswith(str(DATA_ROOT.resolve())) or not path.is_file():
            return self._404()

        size = path.stat().st_size
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        if not rng:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            # 拖进度条时浏览器会主动掐断上一个请求，属正常现象，不该刷一屏 traceback
            try:
                with path.open("rb") as f:
                    while True:
                        chunk = f.read(1 << 16)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass
            return

        m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
        if not m:
            return self._404()
        start = int(m.group(1)) if m.group(1) else 0
        end = int(m.group(2)) if m.group(2) else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(206)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            left = length
            try:
                while left > 0:
                    chunk = f.read(min(1 << 16, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass

    # -- 路由 ------------------------------------------------------------

    def do_GET(self) -> None:                       # noqa: N802
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            return self._static("index.html")
        if p.startswith("/static/"):
            return self._static(p[len("/static/"):])
        if p.startswith("/media/"):
            return self._media(p[len("/media/"):])
        if p == "/api/status":
            st = MGR.status()
            st["hotkey"] = _HOTKEY.label
            st["hasWindow"] = bool(_WIN_HOOKS.get("minimize"))
            return self._send_json(st)
        if p == "/api/projects":
            return self._send_json({"projects": _list_projects()})
        if p == "/api/audio/devices":
            return self._send_json(_audio_devices())
        if p == "/api/project":
            return self._get_project()
        if p == "/api/subtitles":
            return self._get_subtitles()
        if p == "/api/subtitles/srt":
            return self._export_srt()
        if p == "/api/prompter":
            return self._send_json(PROMPTER.status())
        return self._404()

    # -- 编辑（P3）-------------------------------------------------------

    def _get_project(self) -> None:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        proj = _proj_dir((q.get("proj") or [""])[0])
        if proj is None:
            return self._send_json({"error": "项目不存在"}, 404)
        doc = EDITOR.doc(proj)
        with doc.lock:
            state = doc.state(with_frames=True)
        return self._send_json(state)

    # -- 字幕 -------------------------------------------------------------

    @staticmethod
    def _sub_path(proj: Path) -> Path:
        return proj / "subtitles.json"

    def _get_subtitles(self) -> None:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        proj = _proj_dir((q.get("proj") or [""])[0])
        if proj is None:
            return self._send_json({"error": "项目不存在"}, 404)
        doc = subtitles_util.load(self._sub_path(proj))
        return self._send_json({"proj": str(proj), "subtitles": doc})

    def _set_subtitles(self, body: dict) -> None:
        # 注意：body 必须由 do_POST 传入。这里再调 _read_json() 会二次读 rfile，
        # 而 Content-Length 已被读完 -> read() 一直阻塞到客户端超时。
        if MGR.busy():
            return self._send_json({"error": "任务运行中，稍后再编辑"}, 409)
        proj = _proj_dir(body.get("proj") or "")
        if proj is None:
            return self._send_json({"error": "项目不存在"}, 404)
        doc = subtitles_util.normalize(body.get("doc") or {})
        subtitles_util.save(self._sub_path(proj), doc)
        return self._send_json({"ok": True, "subtitles": doc})

    def _import_srt(self, body: dict) -> None:
        if MGR.busy():
            return self._send_json({"error": "任务运行中，稍后再编辑"}, 409)
        proj = _proj_dir(body.get("proj") or "")
        if proj is None:
            return self._send_json({"error": "项目不存在"}, 404)
        text = body.get("text") or ""
        cues = subtitles_util.parse_srt(text)
        if not cues:
            return self._send_json({"error": "没有解析到任何字幕条目"}, 400)
        cur = subtitles_util.load(self._sub_path(proj))
        mode = body.get("mode") or "replace"
        if mode == "append":
            cur["cues"] = cur["cues"] + cues
        else:
            cur["cues"] = cues
        doc = subtitles_util.normalize(cur)
        subtitles_util.save(self._sub_path(proj), doc)
        return self._send_json({"ok": True, "imported": len(cues),
                                "total": len(doc["cues"]), "subtitles": doc})

    def _export_srt(self) -> None:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        proj = _proj_dir((q.get("proj") or [""])[0])
        if proj is None:
            return self._send_json({"error": "项目不存在"}, 404)
        doc = subtitles_util.load(self._sub_path(proj))
        text = subtitles_util.to_srt(doc["cues"])
        data = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Disposition",
                         f'attachment; filename="{proj.name.rsplit(".", 1)[0]}.srt"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _edit(self, proj: Path, fn) -> None:
        """编辑请求统一入口：渲染/录制期间禁止改文件，避免与子进程抢同一份 json。"""
        if MGR.busy():
            return self._send_json({"error": "任务运行中，稍后再编辑"}, 409)
        doc = EDITOR.doc(proj)
        with doc.lock:
            fn(doc)
            state = doc.state(with_frames=True)
        return self._send_json(state)

    def do_POST(self) -> None:                      # noqa: N802
        p = urllib.parse.urlparse(self.path).path
        body = self._read_json()
        try:
            if p == "/api/window/minimize":
                return self._send_json({"ok": minimize_window()})
            if p == "/api/window/restore":
                return self._send_json({"ok": restore_window()})
            if p == "/api/record/prefs":
                for k in ("display", "fps", "qp", "encoder", "duration",
                          "systemDevice", "micDevice", "autoMinimize"):
                    if k in body:
                        _REC_PREFS[k] = body[k]
                return self._send_json({"ok": True, "hotkey": _HOTKEY.label})
            if p == "/api/record/start":
                for k in ("display", "fps", "qp", "encoder", "duration",
                          "systemDevice", "micDevice", "autoMinimize"):
                    if k in body:
                        _REC_PREFS[k] = body[k]
                t = MGR.start_record(
                    display=int(body.get("display", 0)),
                    fps=int(body.get("fps", 60)),
                    qp=int(body.get("qp", 18)),
                    encoder=body.get("encoder", "auto"),
                    duration=float(body["duration"]) if body.get("duration") else None,
                    system_device=body.get("systemDevice") or None,
                    mic_device=body.get("micDevice") or None,
                )
                return self._send_json({"ok": True, "task": t.snapshot()})
            if p == "/api/prompter/start":
                return self._send_json(PROMPTER.start(
                    body.get("text") or "",
                    speed=float(body.get("speed") or 1.0),
                    font_size=int(body.get("fontSize") or 34),
                    alpha=float(body.get("alpha") or 0.88),
                    height_pct=float(body.get("heightPct") or 0.24),
                    at_bottom=bool(body.get("atBottom")),
                ))
            if p == "/api/prompter/stop":
                return self._send_json(PROMPTER.stop())
            if p == "/api/prompter/pause":
                return self._send_json(PROMPTER.pause(bool(body.get("paused", True))))
            if p == "/api/prompter/speed":
                return self._send_json(PROMPTER.set_speed(float(body.get("speed") or 1.0)))
            if p == "/api/subtitles":
                return self._set_subtitles(body)
            if p == "/api/subtitles/srt":
                return self._import_srt(body)
            if p == "/api/record/stop":
                MGR.stop_record()
                return self._send_json({"ok": True})
            if p == "/api/autozoom":
                proj = body.get("proj") or ""
                if not proj:
                    return self._send_json({"error": "缺少 proj"}, 400)
                t = MGR.autozoom(proj)
                return self._send_json({"ok": True, "task": t.snapshot()})
            if p == "/api/render":
                proj = body.get("proj") or ""
                if not proj:
                    return self._send_json({"error": "缺少 proj"}, 400)
                t = MGR.render(
                    proj,
                    padding=body.get("padding"),
                    radius=body.get("radius"),
                    bg_from=body.get("bgFrom"),
                    bg_to=body.get("bgTo"),
                    canvas=body.get("canvas") or None,
                    jobs_=int(body.get("jobs", 1)),
                )
                return self._send_json({"ok": True, "task": t.snapshot()})
            if p == "/api/project/delete":
                if MGR.busy():
                    return self._send_json({"error": "任务运行中，暂不能删除项目"}, 409)
                proj = _proj_dir(body.get("proj") or "")
                if proj is None:
                    return self._send_json({"error": "项目不存在"}, 404)
                # 仅允许删除 recordings/ 下的 .ssproj 目录，防止越界删除
                if proj.suffix != ".ssproj" or proj.parent.resolve() != REC_DIR.resolve():
                    return self._send_json({"error": "只允许删除 recordings 目录下的录制项目"}, 403)
                EDITOR.drop(proj)
                last_err: Exception | None = None
                for _ in range(6):
                    try:
                        shutil.rmtree(proj)
                        last_err = None
                        break
                    except OSError as e:
                        last_err = e
                        time.sleep(0.15)
                if last_err is not None:
                    return self._send_json({"error": f"文件仍被占用，删除失败：{last_err}"}, 409)
                return self._send_json({"ok": True, "projects": _list_projects()})
            if p == "/api/project/open":
                proj = _proj_dir(body.get("proj") or "")
                if proj is None:
                    return self._send_json({"error": "项目不存在"}, 404)
                if sys.platform == "win32":
                    mp4 = proj / "render.mp4"
                    if mp4.is_file():
                        subprocess.Popen(["explorer", "/select,", str(mp4)])
                    else:
                        os.startfile(str(proj))
                return self._send_json({"ok": True, "path": str(proj)})
            if p.startswith("/api/settings") or p.startswith("/api/zoom/"):
                proj = _proj_dir(body.get("proj") or "")
                if proj is None:
                    return self._send_json({"error": "项目不存在"}, 404)
                if p == "/api/settings":
                    return self._edit(proj, lambda d: d.set_settings(body))
                if p == "/api/zoom/move":
                    return self._edit(proj, lambda d: d.move_segment(
                        int(body.get("index", -1)), body.get("cx"),
                        body.get("cy"), body.get("scale"),
                        body.get("t0"), body.get("t1"),
                        body.get("vw"), body.get("vh"),
                        bool(body.get("resetBox"))))
                if p == "/api/zoom/add":
                    cx = body.get("cx")
                    cy = body.get("cy")
                    sc = body.get("scale")
                    return self._edit(proj, lambda d: d.add_segment(
                        float(body.get("t") or 0),
                        float(cx) if cx is not None else d.w / 2.0,
                        float(cy) if cy is not None else d.h / 2.0,
                        float(sc) if sc else 1.8,
                        vw=body.get("vw"), vh=body.get("vh")))
                if p == "/api/zoom/delete":
                    return self._edit(proj, lambda d: d.delete_segment(int(body.get("index", -1))))
                if p == "/api/zoom/undo":
                    return self._edit(proj, lambda d: d.undo())
                if p == "/api/zoom/redo":
                    return self._edit(proj, lambda d: d.redo())
        except RuntimeError as e:
            return self._send_json({"error": str(e)}, 409)
        except Exception as e:                      # noqa: BLE001
            return self._send_json({"error": f"{type(e).__name__}: {e}"}, 500)
        return self._404()


def serve(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd


if __name__ == "__main__":
    import sys

    h = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    p = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
    s = serve(h, p)
    print(f"http://{h}:{p}")
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        pass
