# screen-studio

一个 Screen Studio 类屏幕录制工具的工作骨架。核心设计只有一句话：

> **录制只存两样东西：高码率原始帧序列 + 事件时间线。**
> 自动缩放、平滑光标、背景圆角、动态模糊全部在导出时由渲染器从这两样数据算出来。
> 编辑只改参数，从不重新解码已有视频，所以反复调整零画质损失。

当前进度：**P0 采集 ✅、P1 合成渲染 ✅、P2 自动缩放 ✅、P3 编辑器 🚧** —— 已能从
`.ssproj` 直接产出带背景/圆角/阴影/自动缩放的成片；浏览器版编辑器可录制/预览/缩放/出片，
时间轴 scrub、焦点框拖拽、undo/redo 还在补。P4–P5 见文末路线图。

一键跑通全链路：

```bash
python app/launcher.py                                  # 图形界面（浏览器版编辑器）
```

```bash
python tools/ssr_capture.py   -o out.ssproj -d 0 -t 10   # 录
python tools/autozoom.py        out.ssproj               # 算缩放轨迹
python tools/render.py          out.ssproj               # 出片 -> out.ssproj/render.mp4
```

---

## 1. 实测数据（本机 Windows 10 19045 / NVENC / 1920×1080）

| 项目 | 实测值 |
|---|---|
| 采集后端 | ffmpeg `ddagrab`（Desktop Duplication），**无捕获边框** |
| 分辨率 / 帧率 | 1920×1080 @ 60（VFR，静止画面跳帧） |
| 编码 | `hevc_nvenc` constqp 18，约 1.7 MB / 10 秒 |
| 光标采样 | 125.1 Hz，采样间隔中位 8.0 ms，p99 9.1 ms |
| 进程启动 → 首帧到达 | 实测 1037 ms（必须按首帧对齐，不能按进程启动） |
| 关键帧间隔 | 2 秒（时间轴 scrub 的寻道粒度） |
| 事件文件体积 | 10 分钟 ≈ 3 MB（32 字节定长记录） |

跑一遍自己看：

```bash
python tools/ssr_capture.py -o fixtures/demo.ssproj -d 0 -t 10
python tools/verify_proj.py fixtures/demo.ssproj --strict
```

---

## 2. 目录结构

```
app/
  launcher.py  双击入口：起本地服务 + 自动开浏览器
  server.py    仅标准库的 HTTP 服务（静态页 / JSON API / 支持 Range 的媒体流）
  jobs.py      录制 / autozoom / 渲染的后台任务管理，前端轮询进度
  web/index.html  单文件编辑器界面（零依赖，无构建步骤）
crates/
  events/    光标与按键采集，定长二进制事件流（125Hz）
  capture/   ffmpeg 子进程编排、命令行构造、帧索引生成
  cli/       ssr-record 可执行
tools/
  ssr_capture.py             Python 参考实现（与 Rust 版字节级兼容）
  verify_proj.py             产物校验器，等价于 --inspect
  autozoom.py                自动缩放：事件流 -> 平滑 viewport 轨迹（含 --selftest）
  render.py                  合成渲染：背景/圆角/阴影/缩放/光标 -> NVENC 成片
  cursorfx.py                按事件轨迹重绘矢量光标 + 点击脉冲
  make_synthetic_events.py   合成 golden 轨迹（autozoom 的测试输入）
  move_cursor_probe.py       光标轨迹探针（本机输入注入被禁时用不上）
fixtures/    录制样本 + golden 轨迹 + 渲染结果
```

**为什么渲染不用 Skia**：本机网络只通 GitHub，crates.io 到不了，`skia-safe` 连
`cargo check` 都过不了。而 numpy + PIL 已经装好，PIL 自带 LANCZOS 重采样、
GaussianBlur、抗锯齿圆角遮罩 —— 恰好覆盖 Screen Studio 的全部视觉要素。
代价是没有 GPU 加速（见下方性能数据）；P3 的实时预览需要换成 GPU 管线。

**为什么有两套实现**：本机没有 MSVC 链接器（无 VS Build Tools / LLVM / MinGW），
Rust 代码能 `cargo check` 通过但链接不出 exe。Python 版用于把链路跑通并产出
fixtures，两者共用同一套二进制格式与 project.json schema。
装好 Build Tools 后 `cargo build --release` 出的 `ssr-record` 行为一致。

---

## 3. 产物格式

### `project.json`

```jsonc
{
  "schemaVersion": 1,
  "recordings": [{
    "id": "r1798447971",
    "source": { "kind": "display", "label": "display:0",
                "virtualScreen": { "x": 0, "y": 0, "w": 1920, "h": 1080 }, "dpr": 1.0 },
    "encoder": "hevc_nvenc",
    "clock": "qpc",
    "captureStartUs": 31635000000,   // 进程启动时刻（诊断用）
    "videoT0Us":       31636037000,  // 首帧到达时刻 = 视频 t=0 的锚点
    "eventsT0Us":      31635000000,
    "frameCount": 612,
    "durationUs": 10380000,
    "eventCount": 1363,
    "media": { "video": "media/<id>/video.mkv",
               "index": "media/<id>/frames.idx",
               "events": "media/<id>/events.bin" }
  }],
  "settings": { /* padding / radius / background / shadow / cursor / motionBlur */ }
}
```

时间换算（渲染层唯一需要记住的一条）：

```
video_pts_us = event_t_us - videoT0Us
```

`videoT0Us` 用 `-progress` 的首帧输出测得。用 `captureStartUs` 会整体偏移约 1 秒。

### `events.bin`

header 32 字节 + 定长 32 字节记录，可直接二分查找：

```
header : magic u32 | version u16 | flags u16 | t0_us i64 | x i32 | y i32 | w u32 | h u32
record : t_us i64 | kind u8 | pad[3] | a i32 | b i32 | c i32 | d i32 | pad[4]

kind=1 cursor : a=x, b=y, c=cursor_handle(u32 位模式), d=visible flag
kind=2 button : a=button(1左/2右/3中), b=down, c=x, d=y
kind=3 gap    : a=reason, b=t1 - t0
```

### `frames.idx`

```
header : magic u32 | version u16 | pad u16 | count u64
record : pts_us i64 | dur_us i64 | keyframe u32 | pad u32
```

VFR 必须记真实 pts，不能假设 CFR——`ddagrab` 在画面静止时不出帧。

---

## 4. 快速开始

```bash
# Python 参考实现（本机可直接跑）
python tools/ssr_capture.py -o out.ssproj -d 0 -t 60
python tools/ssr_capture.py -o out.ssproj -d 0            # 回车停止
python tools/verify_proj.py out.ssproj

# 指定编码器
python tools/ssr_capture.py -e libx265 -o out.ssproj -t 5

# Rust 版（需要 MSVC 链接器）
cargo build --release
target/release/ssr-record.exe --out out.ssproj --display 0 --seconds 60
target/release/ssr-record.exe --inspect out.ssproj
```

网络受限时需要给 cargo 加 `--offline`；本工程零外部依赖，可离线构建。

---

## 5. 已修的真 bug（都在这份代码里）

1. **`frames.idx` header 错位 2 字节** —— 写 magic(4) + version(2) 后直接写 count，
   而 count 按 offset 8 读，导致帧数永远读错。补 2 字节 padding。
2. **采样线程静默死亡** —— `CURSORINFO.hCursor` 是无符号句柄，值超 `i32` 时
   `struct.pack` 抛异常，线程无声退出，只有 141 条事件就没了。改为按 u32 位模式转换，
   并给采样循环加异常上报。
3. **时间锚点缺失** —— 一开始拿进程启动时刻当视频 t=0，实测偏 937ms。
   改用 `-progress` 首帧到达时刻。
4. **主控时钟错位** —— 主循环按进程启动计时、ffmpeg 按首帧计时，导致事件尾部比视频
   短 327ms。统一到首帧锚点，`-t` 只做宽松兜底。

---

## 6. 已知限制（不是 bug，是设计边界）

- **Windows 10 上 WGC 必然带捕获边框**：`GraphicsCaptureSession.IsBorderRequired`
  是 Win11 22H2 / SDK 22621 才有的 API。所以 P0 走 DDA（无边框，但只能整屏）。
  单窗口录制要么接受边框+裁边，要么上 Win11。
- **VFR 下 `-t` 不可靠**：静止画面没有帧就没有时间推进。主控必须用墙钟 + `q`。
- **`SetCursorPos` 在本机返回 0**：会话禁止输入注入，所以真实轨迹只能靠人手，
  golden 轨迹用 `make_synthetic_events.py` 合成。
- 尾部 <300ms 的光标空档由渲染层「上一帧延长」填充。
- 未做：音频、HDR、窗口级录制、GPU 纹理零拷贝（P1 之后）。

---

## 7. 路线图

| 阶段 | 内容 | 出口标准 |
|---|---|---|
| **P0** ✅ | 采集 + 事件 + 帧索引 + 项目格式 | 能录 1080p60 并校验回放 |
| **P1** ✅ | 合成渲染：渐变背景 / 抗锯齿圆角 / 高斯阴影 / 缩放采样 + NVENC 导出 | 像素级校验通过（圆角外露背景、阴影压暗、视口不越界） |
| **P2** ✅ | autozoom：兴趣点 → 段生成 → 迟滞 → 临界阻尼弹簧；`--selftest` 断言零过冲 | 合成场景 3 段、scale 顶到 2.00、无越界 |
| **P3** 🚧 | 编辑器：浏览器版界面（录制/预览/缩放/出片）已可用；时间轴 scrub、焦点框拖拽、undo/redo 补齐中。原生 Electron + GPU 预览未做 | scrub ≥ 30fps |
| P4 | 音频双轨 + RNNoise + 4K 硬编导出 | 4K60 ≥ 0.8× 实时 |
| P5 | 动态模糊、矢量光标重绘、背景库、崩溃恢复、签名安装包 | 可发给 10 个用户 |

### 渲染性能实测（1920×1080 输出，1579×888 内容区）

| 项 | 优化前 | 优化后 |
|---|---|---|
| 单帧合成 | 99 ms | **42 ms** |
| 10 秒成片（623 帧） | 62 s（0.16× 实时） | **26 s（0.4× 实时）** |
| 与 LANCZOS 路径的 SSIM | — | **0.9967**（肉眼无差） |

四条优化，全部有实测依据：

1. **阴影烘焙进背景**：阴影只依赖固定的圆角形状，与内容无关 → 背景+阴影合成一次，
   每帧省掉一次整画布 `alpha_composite`（17.6 ms）
2. **圆角只在四角 24×24 混合**：圆角之外全是完全不透明像素，直拷即可。
   混合像素从 140 万降到 2304（省 ~14 ms）
3. **解码改 `rgb24`**：管道带宽降 25%，读取 28.7 → 17.6 ms
4. **`resize` 统一 BILINEAR**：缩小 31 → 15 ms、放大 19 → 9.8 ms；SSIM 0.9967 证明代价可忽略

剩余预算（42 ms 拆解）：解码 17.6 + resize 12 + `asarray` 3.7 + 拷贝/编码 8.5。
**解码与编码是硬成本**，再要提速只能换架构（多进程并行合成，或 GPU 管线）。

### 并行化实测：为什么没有收益（重要，别再重复踩）

`--jobs N` 会把时间轴切成 N 段，各起一个独立进程渲染后拼接。代码可用，但**在这台机器上没有收益**：

| 配置 | 等效耗时 |
|---|---|
| 单进程（`--threads 1`） | 42 ms/帧 |
| 4 线程流水线 | 45 ms/帧（GIL：PIL 的 resize 不释放） |
| 4 进程分段并行（`--jobs 4`） | 40 ms/帧 |

隔离测试定位到根因——**NVENC 硬件编码单元饱和**：

| 场景 | 每路耗时 |
|---|---|
| 1 路 `hevc_nvenc p5` | 9.81 ms/帧 |
| 4 路并发，每路 | **30.5 ms/帧**（慢 3.1×） |
| 4 路并发，总吞吐 | 40 ms/帧等效 —— 与单路相同 |

消费级 GPU 只有一个 NVENC 引擎，多个会话共享它，总吞吐是固定的。所以
"合成只占 16ms、并行掉就能到 20ms" 的推算是错的：真正的瓶颈是解码 17.6 + 编码 8.5，
两者都不随进程数增加而变快。

**要真正突破 42ms，只有三条路**（都需要换架构，不是调参）：
1. GPU 解码 + GPU 合成，避免每帧 6 MB 的 CPU 往返（PIL 做不到，需要 wgpu/OpenGL）
2. 降低输出规格：720p 输出约 25 ms/帧
3. 换硬件

顺带记一个 Windows 坑：**`tempfile.mkdtemp` 在 Windows 上用 mode 0700 建目录，
会摘掉继承的 ACL**，于是子进程里的 ffmpeg 打开输出文件报 `Permission denied`。
分段渲染用 `os.makedirs`（继承父目录 ACL）才正常。

---

## 编码器适配：一份代码同时跑 NVIDIA 和 AMD

同一个程序要跑在两类机器上：开发机（NVIDIA，`hevc_nvenc`）和
目标机 RX 6750 GRE（AMD RDNA2，只有 `hevc_amf` / `h264_amf`）。
所以编码器**不能写死**，必须启动时探测（`tools/encoders.py`）。

候选顺序：`hevc_nvenc → hevc_amf → h264_amf → hevc_qsv → libx265 → libx264`
（`--encoder auto`，默认值）

> **RDNA2 不支持 AV1 硬件编码**（AV1 编码是 RDNA3 才有）。6750 GRE 只能解 AV1，
> 不能编 AV1。所以候选里故意不出现 `av1_amf`——ffmpeg 里有这个编码器名，
> 但在 RDNA2 上跑必然会失败。

探测踩了两个坑，都必须记住：

1. **不能用 `-f null -` 试编码**。null muxer 对部分硬件编码器会报
   `Nothing was written into output file`，产生**假阴性**——明明能用的编码器被判死。
   必须走真封装（`-f matroska -`），并检查真的产出了字节。
2. **AMF 对软件帧（`testsrc2`）会拒绝初始化**，报 `-22 Invalid argument`，
   但对 D3D11 硬件帧正常。所以 AMF 类编码器在软帧探测失败后，
   必须用与录制完全一致的 `ddagrab` 路径**复验**，否则目标机会被误判成
   "无硬编"，一路掉到 CPU 的 `libx265`（慢 5 倍以上）。

**新机器上先验证编码器**：

```bash
python -c "import sys;sys.path.insert(0,'tools');import encoders;print(encoders.all_available('ffmpeg','render'))"
```

6750 GRE 上期望看到 `hevc_amf` 或 `h264_amf` 出现在列表里。若只有 `libx265/libx264`，
说明 AMF 不可用，检查驱动版本（需要较新的 Adrenalin）后重试。

核心算法（P2）已经定型，直接抄这个：

```
// 临界阻尼弹簧，零过冲
a = k * (target - x) - c * v      // c = 2*sqrt(k), k ≈ 120, dt = 1/240s
v += a * dt;  x += v * dt

// viewport 边界钳制，防黑边
halfW = outW / (2*scale)
cx = clamp(cx, halfW, srcW - halfW)
```

---

## 8. 许可

MIT
