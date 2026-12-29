#!/usr/bin/env python3
"""P0 产物校验器 —— 等价于 `ssr-record --inspect`，并额外验证 autozoom 的输入质量。

检查项：
  1. 视频帧索引：帧数、时长、帧间隔分布（VFR 是否真实）、关键帧密度、卡顿
  2. 事件流：光标采样率稳定性、按键事件、缺口记录
  3. 光标轨迹质量：速度分布、停顿段检测 —— 这是 autozoom 第 1 步的输入
  4. 时间对齐：视频时间跨度 vs 事件时间跨度
  5. 音频轨：文件存在、时长不短于视频、48 kHz、t0 锚点存在

用法：
    python tools/verify_proj.py out.ssproj
    python tools/verify_proj.py out.ssproj --strict     # CI 用，失败返回非 0
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import struct
import sys

import audio

EV_MAGIC = 0x53535201
EV_HEADER = struct.Struct("<IHHqiiII")
EV_REC = struct.Struct("<qb3xiiii4x")

IDX_MAGIC = 0x46584E44
IDX_HEADER = struct.Struct("<IHHq")
IDX_REC = struct.Struct("<qqII")

KIND_CURSOR, KIND_BUTTON, KIND_GAP = 1, 2, 3


# --------------------------------------------------------------------------


def read_index(path: str) -> list[tuple[int, int, bool]]:
    with open(path, "rb") as f:
        raw = f.read()
    magic, ver, _pad, count = IDX_HEADER.unpack_from(raw, 0)
    if magic != IDX_MAGIC:
        raise ValueError(f"{path}: bad magic 0x{magic:08X}")
    out = []
    off = IDX_HEADER.size
    for _ in range(count):
        if off + IDX_REC.size > len(raw):
            break
        pts, dur, key, _pad = IDX_REC.unpack_from(raw, off)
        out.append((pts, dur, bool(key)))
        off += IDX_REC.size
    return out


def read_events(path: str):
    with open(path, "rb") as f:
        raw = f.read()
    magic, ver, flags, t0, sx, sy, sw, sh = EV_HEADER.unpack_from(raw, 0)
    if magic != EV_MAGIC:
        raise ValueError(f"{path}: bad magic 0x{magic:08X}")
    n = (len(raw) - EV_HEADER.size) // EV_REC.size
    evs = []
    off = EV_HEADER.size
    for _ in range(n):
        t, kind, a, b, c, d = EV_REC.unpack_from(raw, off)
        evs.append((t, kind, a, b, c, d))
        off += EV_REC.size
    return {"t0": t0, "screen": (sx, sy, sw, sh), "events": evs}


# --------------------------------------------------------------------------


def analyze_cursor(evs) -> dict:
    cur = [(t, a, b) for (t, kind, a, b, c, d) in evs if kind == KIND_CURSOR]
    if len(cur) < 2:
        return {"count": len(cur)}
    span_us = cur[-1][0] - cur[0][0]
    hz = len(cur) / max(span_us / 1e6, 1e-9)

    # 采样间隔稳定性
    dts = [cur[i + 1][0] - cur[i][0] for i in range(len(cur) - 1)]
    dts_pos = [d for d in dts if d > 0]

    # 速度（px/s）
    speeds = []
    for i in range(len(cur) - 1):
        dt = (cur[i + 1][0] - cur[i][0]) / 1e6
        if dt <= 0:
            continue
        dx = cur[i + 1][1] - cur[i][1]
        dy = cur[i + 1][2] - cur[i][2]
        speeds.append(((dx * dx + dy * dy) ** 0.5) / dt)

    # 停顿段：v < 40 px/s 持续 > 250ms
    dwells = []
    run_start = None
    for i, (t, x, y) in enumerate(cur):
        v = speeds[i] if i < len(speeds) else 0.0
        if v < 40.0:
            if run_start is None:
                run_start = t
        else:
            if run_start is not None and t - run_start >= 250_000:
                dwells.append((run_start, t))
            run_start = None
    if run_start is not None and cur[-1][0] - run_start >= 250_000:
        dwells.append((run_start, cur[-1][0]))

    speeds_sorted = sorted(speeds)
    n = len(speeds_sorted)

    def pct(p: float) -> float:
        return speeds_sorted[min(n - 1, int(n * p))] if n else 0.0

    # 覆盖范围（用于判断是否有足够空间做 zoom）
    xs = [c[1] for c in cur]
    ys = [c[2] for c in cur]

    return {
        "count": len(cur),
        "span_us": span_us,
        "hz": hz,
        "dt_med_us": statistics.median(dts_pos) if dts_pos else 0,
        "dt_p99_us": sorted(dts_pos)[int(len(dts_pos) * 0.99)] if dts_pos else 0,
        "v_max": speeds_sorted[-1] if n else 0.0,
        "v_p50": pct(0.5),
        "v_p90": pct(0.9),
        "dwells": dwells,
        "bbox": (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)),
        "t_first": cur[0][0],
        "t_last": cur[-1][0],
    }


def analyze(path: str, strict: bool) -> int:
    proj_path = os.path.join(path, "project.json")
    if not os.path.exists(proj_path):
        print(f"错误: {proj_path} 不存在", file=sys.stderr)
        return 2
    with open(proj_path, "r", encoding="utf-8") as f:
        proj = json.load(f)

    print(f"项目: {os.path.abspath(path)}")
    print(f"schemaVersion={proj.get('schemaVersion')}  录制数={len(proj.get('recordings', []))}")

    fails: list[str] = []

    for rec in proj.get("recordings", []):
        rid = rec["id"]
        media = os.path.join(path, "media", rid)
        print(f"\n[{rid}]  编码={rec.get('encoder')}  源={rec['source'].get('label')}")

        # ---- 帧索引 ----
        idx = os.path.join(media, "frames.idx")
        if not os.path.exists(idx):
            fails.append(f"{rid}: 缺 frames.idx")
            continue
        frames = read_index(idx)
        if len(frames) < 2:
            fails.append(f"{rid}: 帧数不足 ({len(frames)})")
            continue
        dur_us = frames[-1][0] + frames[-1][1] - frames[0][0]
        keys = sum(1 for f in frames if f[2])
        dts = [frames[i + 1][0] - frames[i][0] for i in range(len(frames) - 1)]
        dt_med = statistics.median(dts)
        dt_max = max(dts)
        dt_min = min(dts)
        fps = len(frames) / max(dur_us / 1e6, 1e-9)
        print(f"  帧: {len(frames)} 帧 / {dur_us/1e6:.2f}s  → {fps:.2f} fps  关键帧 {keys}"
              f" (每 {dur_us/1e6/max(keys,1):.1f}s)")
        print(f"  帧间隔: 中位 {dt_med}us  最小 {dt_min}us  最大 {dt_max}us"
              f"  {'VFR' if dt_max > dt_med * 1.5 else 'CFR'}")

        # 声明值 vs 实际值
        if rec.get("frameCount") not in (None, len(frames)):
            fails.append(f"{rid}: project.json frameCount={rec['frameCount']} 与实际 {len(frames)} 不符")

        # ---- 音频（P4）----
        # 校验三件事：文件真的在、时长不比视频短、采样规格与锚点合理。
        # 音频比视频长是正常的（采集进程晚停），渲染端会 atrim。
        atracks = (rec.get("audio") or {}).get("tracks") or []
        print(f"  音频: {len(atracks)} 轨")
        for tr in atracks:
            kind = tr.get("kind", "?")
            rel = tr.get("file") or ""
            ap = os.path.join(path, rel)
            if not rel or not os.path.exists(ap):
                fails.append(f"{rid}: 音频轨 {kind} 文件缺失 ({rel or '未记录'})")
                continue
            info = audio.probe(ap)
            adur = info.get("durationUs") or tr.get("durationUs") or 0
            sr = info.get("sampleRate") or tr.get("sampleRate") or 0
            ch = info.get("channels") or tr.get("channels") or 0
            t0 = tr.get("t0Us")
            vt0 = rec.get("videoT0Us")
            off_ms = (t0 - vt0) / 1000.0 if (t0 and vt0) else 0.0
            print(f"    {kind:<6} {os.path.basename(ap):<18} {adur/1e6:.2f}s "
                  f"{sr}Hz/{ch}ch  t0 {off_ms:+.0f}ms  {os.path.getsize(ap)/1024:.0f}KB")
            if adur < dur_us - 250_000:
                fails.append(f"{rid}: 音频轨 {kind} 比视频短 "
                             f"{(dur_us - adur)/1000:.0f}ms（>250ms）")
            if sr != audio.SAMPLE_RATE:
                fails.append(f"{rid}: 音频轨 {kind} 采样率 {sr} != {audio.SAMPLE_RATE}")
            if not t0:
                fails.append(f"{rid}: 音频轨 {kind} 缺 t0Us 锚点，无法对齐")
            elif abs(off_ms) > 10_000:
                print(f"        注: t0 与视频相差 {off_ms/1000:+.1f}s，超出经验范围，建议核对")

        # ---- 事件 ----
        evp = os.path.join(media, "events.bin")
        if not os.path.exists(evp):
            print("  事件: 无（--no-events）")
            continue
        ew = read_events(evp)
        evs = ew["events"]
        buttons = [e for e in evs if e[1] == KIND_BUTTON]
        gaps = [e for e in evs if e[1] == KIND_GAP]
        cur = analyze_cursor(evs)

        print(f"  事件: {len(evs)} 条  按键 {len(buttons)}  缺口 {len(gaps)}")
        if cur.get("count", 0) >= 2:
            print(f"  光标: {cur['count']} 样本 / {cur['span_us']/1e6:.2f}s → {cur['hz']:.1f} Hz")
            print(f"        采样间隔 中位 {cur['dt_med_us']}us  p99 {cur['dt_p99_us']}us")
            print(f"        速度 p50 {cur['v_p50']:.0f} px/s  p90 {cur['v_p90']:.0f}  max {cur['v_max']:.0f}")
            bx, by, bw, bh = cur["bbox"]
            print(f"        活动范围 ({bx},{by}) {bw}x{bh}")
            print(f"        停顿段 {len(cur['dwells'])} 个")
            for t0, t1 in cur["dwells"][:8]:
                print(f"          {t0/1e6:6.2f}s → {t1/1e6:6.2f}s  ({(t1-t0)/1e3:.0f}ms)")

            # autozoom 可行性的最低要求
            if cur["hz"] < 100:
                fails.append(f"{rid}: 光标采样率 {cur['hz']:.1f}Hz < 100Hz，时间重映射会抖")
            if cur["dt_p99_us"] > 40_000:
                fails.append(f"{rid}: 采样间隔 p99 {cur['dt_p99_us']}us 过大（>40ms）")

            # 时间对齐：videoT0Us 是视频 t=0 的墙钟锚点（首帧到达时刻）
            skip = dur_us / 1e6
            ev_span = cur["span_us"] / 1e6
            csu = rec.get("captureStartUs")
            vt0 = rec.get("videoT0Us")
            if vt0:
                lead_ms = (vt0 - csu) / 1000.0 if csu else 0.0
                tail_ms = (cur["t_last"] - vt0 - dur_us) / 1000.0
                print(f"  对齐: 启动延迟 {lead_ms:+.0f}ms  事件尾部余量 {tail_ms:+.0f}ms"
                      f"  (视频 {skip:.2f}s / 事件 {ev_span:.2f}s)")
                if tail_ms < -300:
                    # 尾部空档来源：发 q 后 ffmpeg 仍会 flush 掉缓冲里的几帧，
                    # 加上 -progress 100ms 的锚点粒度。渲染层用上一帧延长填充，无视觉影响。
                    fails.append(f"{rid}: 事件止于视频结束前 {-tail_ms:.0f}ms（>300ms）")
                if lead_ms > 5000:
                    fails.append(f"{rid}: 启动延迟 {lead_ms:.0f}ms 异常")
            elif csu:
                off_ms = (cur["t_first"] - csu) / 1000.0
                print(f"  对齐: 无 videoT0Us，首样本距进程启动 {off_ms:+.0f}ms（粗估）")
            else:
                drift_ms = abs(skip - ev_span) * 1000
                print(f"  对齐: 无锚点，视频 {skip:.2f}s vs 事件 {ev_span:.2f}s 差 {drift_ms:.0f}ms")
        else:
            fails.append(f"{rid}: 光标样本不足")

        # VFR 下静止画面不出帧是正确行为，只把 >500ms 视为真正的停摆
        if dt_max > 500_000:
            fails.append(f"{rid}: 存在 {dt_max/1000:.0f}ms 的帧间隔（录制停摆）")
        elif dt_max > 100_000:
            print(f"        注: 最大间隔 {dt_max/1000:.0f}ms —— VFR 下静止画面跳过帧，属正常")

    if fails:
        print("\n问题:")
        for f in fails:
            print("  ✗ " + f)
        if strict:
            return 1
        print("  （--strict 下将返回非 0）")
    else:
        print("\n全部检查通过 ✓")

    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("proj")
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args()
    return analyze(a.proj, a.strict)


if __name__ == "__main__":
    raise SystemExit(main())
