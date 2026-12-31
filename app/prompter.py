#!/usr/bin/env python3
"""prompter —— 提词器控制器。

真正的窗口在 `prompter_win.py` 里，以独立子进程运行。原因见那个文件的头部注释：
Tk 的 mainloop 放在后台线程里会在退出时触发 `Tcl_AsyncDelete` 并打崩进程。

这层只负责：起进程、收启动结果（是否成功排除捕获）、暂停/恢复、停止。
暂停通过一个标志文件传递，窗口进程每帧检查——比跨进程发消息简单可靠。

技术前提（本机实测）：`SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`
对 ddagrab 生效，窗口区像素 94.8% -> 0.0%，即窗口在桌面可见、录屏里消失。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
WIN_SCRIPT = HERE / "prompter_win.py"
PAUSE_FILE = HERE.parent / "recordings" / ".prompter_paused"


class Prompter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._excluded = False
        self._note = ""
        self._speed = 1.0
        self._paused = False

    # -- 状态 -----------------------------------------------------------

    def status(self) -> dict:
        with self._lock:
            alive = self._proc is not None and self._proc.poll() is None
            return {
                "running": alive,
                "paused": self._paused,
                "speed": self._speed,
                "excluded": self._excluded,
                "note": self._note,
            }

    def set_speed(self, v: float) -> dict:
        # 速度在启动时固定（改速需要重启窗口），这里记录以便下次用
        with self._lock:
            self._speed = max(0.1, min(8.0, float(v)))
        return self.status()

    def pause(self, flag: bool = True) -> dict:
        with self._lock:
            self._paused = bool(flag)
        try:
            PAUSE_FILE.parent.mkdir(parents=True, exist_ok=True)
            if flag:
                PAUSE_FILE.write_text("1", encoding="utf-8")
            elif PAUSE_FILE.exists():
                PAUSE_FILE.unlink()
        except Exception:                                    # noqa: BLE001
            pass
        return self.status()

    def toggle_pause(self) -> dict:
        return self.pause(not self._paused)

    # -- 生命周期 -------------------------------------------------------

    def start(self, text: str, speed: float = 1.0, font_size: int = 34,
              alpha: float = 0.88, height_pct: float = 0.24,
              at_bottom: bool = False) -> dict:
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "台词为空", **self.status()}

        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": False, "error": "提词器已在运行", **self.status()}
            self._excluded = False
            self._note = ""
            self._speed = max(0.1, min(8.0, float(speed)))
            self._paused = False
            try:
                if PAUSE_FILE.exists():
                    PAUSE_FILE.unlink()
            except Exception:                                # noqa: BLE001
                pass

            payload = json.dumps({
                "text": text,
                "speed": self._speed,
                "fontSize": int(font_size),
                "alpha": float(alpha),
                "heightPct": float(height_pct),
                "atBottom": bool(at_bottom),
                "pauseFile": str(PAUSE_FILE),
            }).encode("utf-8")

            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(WIN_SCRIPT)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                )
                proc.stdin.write(payload)
                proc.stdin.close()
            except Exception as e:                           # noqa: BLE001
                self._note = f"launch failed: {type(e).__name__}: {e}"
                return {"ok": False, "error": self._note, **self.status()}

            self._proc = proc

        # 读子进程第一行，确认窗口是否真的把捕获排除掉了
        note = ""
        try:
            line = proc.stdout.readline().decode("utf-8", "replace").strip()
            if line:
                info = json.loads(line)
                with self._lock:
                    self._excluded = bool(info.get("excluded"))
                    self._note = str(info.get("note") or "")
                note = self._note
        except Exception as e:                               # noqa: BLE001
            with self._lock:
                self._note = f"no handshake: {type(e).__name__}"

        return {"ok": True, "excluded": self._excluded, "note": note, **self.status()}

    def stop(self) -> dict:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._paused = False
        try:
            if PAUSE_FILE.exists():
                PAUSE_FILE.unlink()
        except Exception:                                    # noqa: BLE001
            pass
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:                                # noqa: BLE001
                try:
                    proc.kill()
                except Exception:                            # noqa: BLE001
                    pass
        return self.status()
