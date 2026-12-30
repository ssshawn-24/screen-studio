#!/usr/bin/env python3
"""jobs —— 录制 / autozoom / 渲染的任务管理。

设计约束（来自这台机器的实测）：
- pip 不可用，所以界面不能引入任何第三方库；后端只用标准库 + 现有 tools/ 脚本。
- 所有耗时操作都是 subprocess 调 tools/ 下的脚本，避免把 CLI 逻辑复制一遍。
- http.server 是 ThreadingHTTPServer，所以任务在后台线程里跑，前端轮询状态。

录制的手动停止：ssr_capture.py 不带 -t 时会阻塞读 stdin 一行，所以往子进程
stdin 写一个换行就能让它优雅收尾（它内部会发 q 给 ffmpeg 并写完文件尾）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
TOOLS = ROOT / "tools"
DATA_ROOT = (Path(sys.executable).resolve().parent
             if getattr(sys, "frozen", False) else ROOT)
REC_DIR = DATA_ROOT / "recordings"

# 打包后 sys.executable 是 app 自己的 exe，不能当解释器用。launcher.py 里留了
# `--run <script.py>` 的分发入口：冻结状态下所有子进程都走它。
FROZEN = bool(getattr(sys, "frozen", False))
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def tool_cmd(script: str) -> list[str]:
    """跑 tools/ 下某个脚本的命令行前缀。源码运行用当前解释器，打包后用自身 exe。"""
    if FROZEN:
        return [sys.executable, "--run", script]
    # -u：子进程 stdout 被管道接走时默认块缓冲，进度和 traceback 会憋到退出才吐，
    # 界面上就是"录制中一直没日志 / 失败了看不见原因"。
    return [sys.executable, "-u", script]


FRAME_RE = re.compile(r"(\d+)/(\d+)\s+frames")


def _kill_tree(pid: int) -> None:
    """杀掉整棵进程树。

    只 kill 直接子进程会留孤儿：ssr_capture 下面还有 ffmpeg（以及每轨音频的
    ffmpeg），进程死了它们照样在录屏/占着文件句柄。所以走 taskkill /T。
    """
    if os.name != "nt":
        return
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:                           # noqa: BLE001
        pass


def _list_projects() -> list[dict]:
    """扫描 recordings/ 下的 .ssproj 目录。"""
    out = []
    if not REC_DIR.is_dir():
        return out
    for d in sorted(REC_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not d.is_dir() or d.suffix != ".ssproj":
            continue
        proj_json = d / "project.json"
        if not proj_json.exists():
            continue
        try:
            meta = json.loads(proj_json.read_text(encoding="utf-8"))
            rec = meta["recordings"][0]
        except Exception:
            continue
        media = d / "media" / rec["id"]
        render = d / "render.mp4"
        zoom = d / "zoom.json"
        audio_tracks = (rec.get("audio") or {}).get("tracks") or []
        # 成片是否过期：编译期输入（设置/缩放轨迹）比 render.mp4 新，说明改了参数没重出
        stale = False
        if render.exists():
            rmt = render.stat().st_mtime
            stale = any(p.exists() and p.stat().st_mtime > rmt for p in (proj_json, zoom))
        out.append({
            "name": d.name,
            "path": str(d),
            "id": rec["id"],
            "encoder": rec.get("encoder", "?"),
            "frameCount": rec.get("frameCount", 0),
            "durationUs": rec.get("durationUs", 0),
            "eventCount": rec.get("eventCount", 0),
            "createdUnix": rec.get("createdUnix") or meta.get("createdUnix", 0),
            "hasZoom": zoom.exists(),
            "hasRender": render.exists(),
            "renderStale": stale,
            "renderSize": render.stat().st_size if render.exists() else 0,
            "videoReady": (media / "video.mkv").exists(),
            "audioTracks": len(audio_tracks),
            "audioKinds": [t.get("kind", "") for t in audio_tracks],
        })
    return out


class Task:
    def __init__(self, kind: str, label: str, proj: str = ""):
        self.kind = kind
        self.label = label
        self.proj = proj
        self.proc: subprocess.Popen | None = None
        self.log: list[str] = []
        self.state = "idle"        # idle | running | done | error | stopped
        self.progress = 0.0
        self.done_frames = 0
        self.total_frames = 0
        self.error = ""
        self.started = time.time()
        self.ended = 0.0
        self._lock = threading.Lock()

    def push(self, line: str) -> None:
        with self._lock:
            self.log.append(line)
            if len(self.log) > 400:
                del self.log[:100]
        m = FRAME_RE.search(line)
        if m:
            d, t = int(m.group(1)), int(m.group(2))
            with self._lock:
                self.done_frames, self.total_frames = d, t
                self.progress = (d / t) if t else 0.0

    def snapshot(self) -> dict:
        with self._lock:
            # 跑着的时候只回最近几行省带宽；结束（尤其失败）时多回一些，
            # 否则子进程的 traceback 恰好被截掉，界面上只剩一句没用的退出码。
            tail = self.log[-12:] if self.state == "running" else self.log[-40:]
            return {
                "kind": self.kind,
                "label": self.label,
                "proj": self.proj,
                "state": self.state,
                "progress": round(self.progress, 3),
                "doneFrames": self.done_frames,
                "totalFrames": self.total_frames,
                "error": self.error,
                "elapsed": round((self.ended or time.time()) - self.started, 1),
                "logTail": tail,
            }

    def tail(self, n: int) -> list[str]:
        with self._lock:
            return self.log[-n:]

    def fail(self, msg: str) -> None:
        with self._lock:
            self.state = "error"
            self.error = msg


class Manager:
    """全局单任务：同一时刻只允许一个录制或渲染在跑。"""

    def __init__(self) -> None:
        self.task: Task | None = None
        self._lock = threading.Lock()
        self._stop_flag = threading.Event()
        self.on_task_done = None

    # -- 公共 -------------------------------------------------------------

    def status(self) -> dict:
        with self._lock:
            t = self.task.snapshot() if self.task else None
        return {"task": t, "projects": _list_projects()}

    def busy(self) -> bool:
        with self._lock:
            return self.task is not None and self.task.state == "running"

    # -- 录制 -------------------------------------------------------------

    def start_record(self, display: int = 0, fps: int = 60, qp: int = 18,
                     encoder: str = "auto", duration: float | None = None,
                     system_device: str | None = None,
                     mic_device: str | None = None) -> Task:
        if self.busy():
            raise RuntimeError("已有任务在运行")
        REC_DIR.mkdir(parents=True, exist_ok=True)
        name = time.strftime("rec-%Y%m%d-%H%M%S") + ".ssproj"
        out = REC_DIR / name

        cmd = tool_cmd(str(TOOLS / "ssr_capture.py")) + ["-o", str(out),
               "-d", str(display), "--fps", str(fps), "--qp", str(qp),
               "-e", encoder]
        # 两条轨各自指定设备；都没选就不录音频（--audio none），避免在无设备的机器上
        # 每次录制都跑一遍设备枚举。
        if system_device and mic_device:
            mode = "both"
        elif system_device:
            mode = "system"
        elif mic_device:
            mode = "mic"
        else:
            mode = "none"
        cmd += ["--audio", mode]
        if system_device:
            cmd += ["--system-device", system_device]
        if mic_device:
            cmd += ["--mic-device", mic_device]
        if duration:
            cmd += ["-t", str(duration)]

        task = Task("record", f"录制 {name}", str(out))
        with self._lock:
            self.task = task
        threading.Thread(target=self._run, args=(task, cmd, True), daemon=True).start()
        return task

    def stop_record(self) -> None:
        with self._lock:
            t = self.task
        if not t or not t.proc:
            return
        try:
            if t.proc.stdin:
                t.proc.stdin.write("\n")     # ssr_capture 读到一行就收尾
                t.proc.stdin.flush()
        except Exception:
            pass

    def shutdown(self, timeout: float = 12.0) -> None:
        """关窗时收摊：保证返回后不再有子进程在跑。

        先走优雅路径（写 stdin 换行 → ssr_capture 给 ffmpeg 发 q 并写完文件尾，
        这个过程本身要几秒）。超时才整棵进程树强杀——强杀会留下没封装的 mkv，
        但总比关不掉窗口、留一堆孤儿 ffmpeg 强。
        """
        with self._lock:
            t = self.task
        if t is None:
            return
        proc = t.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.write("\n")
                proc.stdin.flush()
        except Exception:                       # noqa: BLE001
            pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            if t.proc is None:                  # _run 的 finally 已经把 proc 清掉
                return
            time.sleep(0.05)
        proc = t.proc
        if proc is not None and proc.poll() is None:
            _kill_tree(proc.pid)
            try:
                proc.wait(timeout=5)
            except Exception:                   # noqa: BLE001
                try:
                    proc.kill()
                except Exception:               # noqa: BLE001
                    pass

    # -- autozoom / 渲染 ---------------------------------------------------

    def autozoom(self, proj: str) -> Task:
        if self.busy():
            raise RuntimeError("已有任务在运行")
        cmd = tool_cmd(str(TOOLS / "autozoom.py")) + [proj]
        task = Task("autozoom", f"自动缩放 {os.path.basename(proj)}", proj)
        with self._lock:
            self.task = task
        threading.Thread(target=self._run, args=(task, cmd, False), daemon=True).start()
        return task

    def render(self, proj: str, padding: int | None = None, radius: int | None = None,
               bg_from: str | None = None, bg_to: str | None = None,
               canvas: str | None = None, jobs_: int = 1) -> Task:
        if self.busy():
            raise RuntimeError("已有任务在运行")
        out = os.path.join(proj, "render.mp4")
        cmd = tool_cmd(str(TOOLS / "render.py")) + [proj, "--out", out]
        if padding is not None:
            cmd += ["--padding", str(padding)]
        if radius is not None:
            cmd += ["--radius", str(radius)]
        if bg_from:
            cmd += ["--bg-from", bg_from]
        if bg_to:
            cmd += ["--bg-to", bg_to]
        if canvas:
            cmd += ["--canvas", canvas]
        if jobs_ and jobs_ > 1:
            cmd += ["--jobs", str(jobs_)]

        task = Task("render", f"渲染 {os.path.basename(proj)}", proj)
        with self._lock:
            self.task = task
        threading.Thread(target=self._run, args=(task, cmd, False), daemon=True).start()
        return task

    # -- 执行 -------------------------------------------------------------

    def _run(self, task: Task, cmd: list[str], interactive: bool) -> None:
        with task._lock:
            task.state = "running"
        task.push("$ " + " ".join(cmd))
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        # 子进程 stdout 是管道，Windows 默认按 GBK 写，这里按 UTF-8 解码就是乱码
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(DATA_ROOT),
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=_NO_WINDOW,
            )
            task.proc = proc
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if line:
                    task.push(line)
            rc = proc.wait()
            if rc == 0:
                with task._lock:
                    task.state = "done"
                    task.progress = 1.0
            else:
                task.fail(self._error_text(task, rc))
        except Exception as e:                      # noqa: BLE001
            task.fail(f"{type(e).__name__}: {e}")
        finally:
            task.ended = time.time()
            task.proc = None
            cb = self.on_task_done
            if cb:
                try:
                    cb(task)
                except Exception:                   # noqa: BLE001
                    pass

    @staticmethod
    def _error_text(task: Task, rc: int) -> str:
        """子进程非零退出时，把最后几行输出当成原因带出去（界面要能直接看见）。"""
        lines = [ln for ln in task.tail(40)[1:] if ln.strip()][-8:]
        detail = "\n".join(lines)
        return f"退出码 {rc}\n{detail}" if detail else f"退出码 {rc}"
