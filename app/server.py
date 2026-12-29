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
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from jobs import Manager, _list_projects

ROOT = Path(__file__).resolve().parent.parent
WEB = Path(__file__).resolve().parent / "web"

MGR = Manager()


class Handler(BaseHTTPRequestHandler):
    server_version = "ScreenStudio/0.1"

    def log_message(self, fmt, *args):   # 静音访问日志
        pass

    # -- 工具 ------------------------------------------------------------

    def _send_json(self, obj, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, data: bytes, ctype: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
        path = (ROOT / rel).resolve()
        if not str(path).startswith(str(ROOT.resolve())) or not path.is_file():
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
            with path.open("rb") as f:
                while True:
                    chunk = f.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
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
            while left > 0:
                chunk = f.read(min(1 << 16, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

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
            return self._send_json(MGR.status())
        if p == "/api/projects":
            return self._send_json({"projects": _list_projects()})
        return self._404()

    def do_POST(self) -> None:                      # noqa: N802
        p = urllib.parse.urlparse(self.path).path
        body = self._read_json()
        try:
            if p == "/api/record/start":
                t = MGR.start_record(
                    display=int(body.get("display", 0)),
                    fps=int(body.get("fps", 60)),
                    qp=int(body.get("qp", 18)),
                    encoder=body.get("encoder", "auto"),
                    duration=float(body["duration"]) if body.get("duration") else None,
                )
                return self._send_json({"ok": True, "task": t.snapshot()})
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
