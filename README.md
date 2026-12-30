# screen-studio

一个 Screen Studio 类屏幕录制工具的工作骨架。核心设计只有一句话：

> **录制只存两样东西：高码率原始帧序列 + 事件时间线。**
> 自动缩放、平滑光标、背景圆角、动态模糊全部在导出时由渲染器从这两样数据算出来。
> 编辑只改参数，从不重新解码已有视频，所以反复调整零画质损失。

当前进度：**P0 采集 ✅、P1 合成渲染 ✅、P2 自动缩放 ✅、P3 编辑器 ✅、P4 音频与 4K ✅、P5 GPU 合成 + 动态模糊 + 安装包 ✅、P6 实时预览与工作室体验打磨 ✅**
—— 录屏同时可采系统声音与麦克风两条独立音轨，导出时按各自锚点对齐、混音、降噪；
4K 导出走 GPU 管线（自动适配 `cuda` / `d3d11va` / 软解 → `libplacebo` 合成 → NVENC/AMF，兼容 FFmpeg 9+ `-/filter_complex`），RX 6750 GRE 实测 4K60 达 **0.92–0.97× 实时**；动态模糊按视口速度自适应，静止画面逐位相同；
**取景比例、输出画布与单段调焦框彼此独立**，手动放大最高支持 **8.0×**（最小单边 120px），每个缩放段可 8 向自由拖拽宽高并在成片与预览中无拉伸平滑变形；
编辑器升级为四标签工作室界面，内置 **60fps 实时合成预览**、8 套渐变背景预设、**3 种智能跟焦风格**（含死区+140ms 预判跟焦、片头片尾过滤）、时间轴入出点裁剪、零相位光标防抖与大小控制、项目删除与目录定位，以及 **3 秒倒计时 + 自动最小化 + 全局快捷键（`Alt+Shift+R`）+ 录完自动跟焦**；
`tools/build_dist.py` 以 `--windowed` + 全子进程 `CREATE_NO_WINDOW` 打出全程零黑框的原生桌面包，并自动保留已有录像目录。数据见 §9。

一键跑通全链路：

```bash
python app/launcher.py                    # 桌面窗口（双击 exe 也是这条路）
python app/launcher.py --browser           # 浏览器兜底（不依赖任何第三方包）
```

```bash
python tools/ssr_capture.py   -o out.ssproj -d 0 -t 10   # 录
python tools/autozoom.py        out.ssproj               # 算缩放轨迹
python tools/render.py          out.ssproj               # 出片 -> out.ssproj/render.mp4
```

> 桌面窗口需要一次 `python -m pip install pywebview`（外加系统自带的 WebView2 运行时）；
> 不想装就走 `--browser`，两条路用的是同一个本地服务和同一个 `app/web/index.html`。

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
| 音频轨 | 48 kHz / 2ch FLAC，约 0.3 MB / 分钟 / 轨（实测 11 s ≈ 30–37 KB） |
| 音频对齐误差 | 补静音 +5 ms；掐头 +30 ms（含 AAC 编码器 priming） |
| 4K60 硬编吞吐 | 58.8 fps ≈ 0.98× 实时（NVENC，600 帧 / 10.21 s，0 丢帧） |
| 4K 导出合成（CPU/PIL） | 300 ms/帧 ≈ 0.06× 实时（见 §9.4） |
| 4K 导出合成（GPU） | **50.5 ms/帧 ≈ 0.33× 实时（5.9× 于 CPU）** |
| 动态模糊开销 | +6.0 ms/帧（1080p，+12.7%），静止画面 0 开销 |

跑一遍自己看：

```bash
python tools/ssr_capture.py -o fixtures/demo.ssproj -d 0 -t 10
python tools/verify_proj.py fixtures/demo.ssproj --strict
```

---

## 2. 目录结构

```
app/
  launcher.py  双击入口：桌面窗口（pywebview）/ --browser 浏览器 / --serve 只起服务
  desktop.py   桌面外壳：原生窗口 + WebView2，关窗时连录制进程一起收干净
  server.py    仅标准库的 HTTP 服务（静态页 / JSON API / 支持 Range 的媒体流）
  jobs.py      录制 / autozoom / 渲染的后台任务管理，前端轮询进度 + 关窗时的进程树清理
  editor.py    编辑态：设置与焦点框落盘（project.json / zoom.json）+ undo/redo
  web/index.html  单文件编辑器界面（零依赖，无构建步骤）
  web/icon.ico    窗口/任务栏图标（16~256 多尺寸）
crates/
  events/    光标与按键采集，定长二进制事件流（125Hz）
  capture/   ffmpeg 子进程编排、命令行构造、帧索引生成
  cli/       ssr-record 可执行
tools/
  ssr_capture.py             Python 参考实现（与 Rust 版字节级兼容）
  verify_proj.py             产物校验器，等价于 --inspect
  autozoom.py                自动缩放：事件流 -> 平滑 viewport 轨迹（含 --selftest）
  render.py                  合成渲染：背景/圆角/阴影/缩放/光标/动态模糊 -> NVENC 成片
  gpu_render.py              4K 的 GPU 合成管线：cuda 解码 + libplacebo 逐帧变换 + NVENC
  audio.py                   音频：设备枚举 / 采集命令 / 锚点对齐 / 降噪混音滤镜
  cursorfx.py                按事件轨迹重绘矢量光标 + 点击脉冲
  build_dist.py              打包：PyInstaller one-folder + 内置 ffmpeg + zip + 自检
  make_synthetic_events.py   合成 golden 轨迹（autozoom 的测试输入）
  move_cursor_probe.py       光标轨迹探针（本机输入注入被禁时用不上）
fixtures/    录制样本 + golden 轨迹 + 渲染结果
dist/        打包产物（不入库）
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
               "events": "media/<id>/events.bin" },
    "audio": { "tracks": [{            // P4：没有音轨时是空数组
      "kind": "mic",                   // system = 系统声音，mic = 麦克风
      "device": "麦克风 (Realtek(R) Audio)",
      "file": "media/<id>/audio-mic.flac",
      "t0Us": 31635012345,             // 首包到达墙钟（与 videoT0Us 同源）
      "startUs": 31634990000,          // 采集进程启动（诊断用）
      "durationUs": 10390000,
      "sampleRate": 48000, "channels": 2, "sizeBytes": 31000
    }] }
  }],
  "settings": {
    /* padding / radius / background / shadow / cursor / motionBlur */
    "canvas": "1080x1920",          // 成片画布；留空 = 按取景比例推一个默认值
    "zoom": { "aspect": [9, 16] },  // 取景比例（裁切窗口的 w:h）；留空 = 跟随录制
    "audio": {
      "system": { "volume": 0.8, "muted": false },
      "mic":    { "volume": 1.0, "muted": false, "denoise": true,
                  "offsetMs": 0, "rnnoiseModel": "" }
    }
  }
}
```

时间换算（渲染层唯一需要记住的一条）：

```
video_pts_us = event_t_us - videoT0Us

# 音频：每条轨有自己的锚点，不能用视频的
audio_file_time = video_time + (videoT0Us - audioT0Us) / 1e6
```

`videoT0Us` 用 `-progress` 的首帧输出测得。用 `captureStartUs` 会整体偏移约 1 秒。
音频 `t0Us` 用各自 ffmpeg 的 `-progress` 首包输出测得（20 ms 粒度）；两个进程的
启动延迟不同，所以必须各记各的，不能假设同时启动就是同时开始。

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

# 音频：auto = 有设备就录（系统声音 + 麦克风两条独立轨）
python tools/ssr_capture.py -o out.ssproj -d 0 -t 10 --audio both
python tools/ssr_capture.py -o out.ssproj -d 0 -t 10 --audio system \
       --system-device "立体声混音 (Realtek(R) Audio)"
python tools/ssr_capture.py -o out.ssproj -d 0 -t 10 --audio mic --mic-device "麦克风"

# 4K 导出（源可以是 4K，也可以把 1080p 项目导出成 4K 画布）
python tools/render.py out.ssproj --canvas 3840x2160
python tools/render.py out.ssproj --canvas 3840x2160 --padding 0   # 满屏 4K

# 取景比例：命令行 > project.json settings.zoom.aspect > 跟随录制分辨率
# （渲染只认 zoom.json 里的 aspect；画布留空时按取景比例推默认画布）
python tools/autozoom.py out.ssproj --aspect 4:3
python tools/autozoom.py out.ssproj --aspect 9:16      # 竖屏取景，默认画布 1080x1920
python tools/render.py out.ssproj --canvas 1080x1920   # 画布与取景是两件事，可任意组合

# 管线选择：auto（默认，>4MP 且本机支持时走 GPU）/ cpu / gpu
python tools/render.py out.ssproj --canvas 3840x2160 --pipeline gpu
python tools/render.py fixtures/p0-demo.ssproj --pipeline cpu      # 逐位对比用

# 打包成可分发目录 + zip（含 ffmpeg/ffprobe，约 490 MB 目录 / zip 更小）
# 产物：screen-studio.exe（桌面窗口）、启动.cmd、浏览器模式.cmd、WebView2 依赖说明.md
python tools/build_dist.py
python tools/build_dist.py --no-ffmpeg --no-zip                    # 瘦包，要求目标机有 ffmpeg

# Rust 版（需要 MSVC 链接器）
cargo build --release
target/release/ssr-record.exe --out out.ssproj --display 0 --seconds 60
target/release/ssr-record.exe --inspect out.ssproj
```

网络受限时需要给 cargo 加 `--offline`；本工程零外部依赖，可离线构建。

---

## 5. 编辑器（P3）

```bash
python app/launcher.py            # 桌面窗口（默认）：无地址栏，任务栏有自己的图标
python app/launcher.py 9000       # 指定端口（被占用会自动往后挪）
python app/launcher.py --browser  # 浏览器版（不依赖 pywebview，兜底用）
python app/launcher.py --serve    # 只起服务不开界面（排查 / 自检）
```

**为什么是「本地服务 + 原生窗口」而不是 Electron**：窗口用 pywebview 套系统的
WebView2（Edge 内核），包体只多几 MB，里面的界面还是那份零依赖的 `index.html`；
而 `<video>` 是所有方案里唯一能零依赖 60fps 预览 1080p HEVC 的播放器。
Electron 自己带一整个 Chromium（约 150 MB）且要 Node 工具链，成本全花在同一件事上。
浏览器模式（`--browser`）一直保留：pywebview 没装、WebView2 缺失、或者窗口建不起来时
launcher 会自动退过去，功能完全一致。

### 桌面窗口（P5）

| 项 | 行为 |
|---|---|
| 窗口 | 1280×820 起（按屏幕 90% 夹），最小 1024×680 —— 再小就挤不下「250 + 1fr + 280」三栏 |
| 图标 | 标题栏与任务栏都用 `app/web/icon.ico`（16/24/32/48/64/128/256 多尺寸） |
| 依赖 | 系统 WebView2 运行时（Win11 与新版 Win10 自带）；源码运行另需 `pip install pywebview` |
| 关窗 | 先让录制子进程优雅收尾（写 stdin 换行 → 给 ffmpeg 发 `q` 并写完文件尾），超时才 `taskkill /T` 连 ffmpeg 孙进程一起杀；再关 HTTP 服务，最后进程退出 |
| 失败 | 缺 pywebview / 缺 WebView2 / 端口占不上 / 窗口异常 → 弹原生消息框写原因，并追加到 `desktop-error.log`；窗口层不可用时自动回退浏览器模式 |
| 控制台 | 打包版保留控制台但启动即隐藏（`--windowed` 会让 `tools/*.py` 子进程的 stdout 变成 `None`，界面上的采集/渲染日志就全丢了） |

实测（本机 Win10 19045）：窗口 1.5 s 出现；录制中直接点 X → 2.8 s 退出，
`ssr_capture` 与 ffmpeg 均无残留，项目 `project.json` + `video.mkv` 完整封好。

界面能力：

| 区域 | 能力 |
|---|---|
| 左侧 | 项目列表，显示时长/帧数/编码器，成片过期会标「待重出」 |
| 画面 | 原始画面 + 可拖拽焦点框（**框的比例 = 取景比例**）：拖框内移动视口，拖四角改倍率，双击新建缩放段 |
| 时间轴 | 毫秒级 scrub、缩放段条（点击跳转并选中、**拖两端改时长**）、刻度随时间长度自动选步长 |
| 右栏 | padding / radius / 背景色 / **取景比例** / 输出画布 / **动态模糊开关与强度**，**改完立即写回 `project.json`** |
| 顶栏 | 撤销 / 重做（`Ctrl+Z` / `Ctrl+Shift+Z`），录制与任务进度 |

快捷键：`空格` 播放暂停、`←/→` 逐帧（`Shift` 十帧）、`Delete` 删除当前段。

### 取景比例、画布与倍率：三件不同的事

这三个概念最容易被写成一个"比例"管所有事，所以代码里拆成三条独立的轴：

| 概念 | 落盘位置 | 决定什么 |
|---|---|---|
| **取景比例** aspect | `settings.zoom.aspect`，副本写进 `zoom.json.aspect` | 每帧从源画面裁多大一块（视口 vw:vh） |
| **画布** canvas | `settings.canvas` / `render.py --canvas` | 成片分辨率（1920×1080、1080×1920…） |
| **倍率** scale | `zoom.json.segments[].scale` | 在取景比例下往里推多少 |

`fit` = 以取景比例能塞进源画面的最大矩形（`autozoom.fit_size`）：

```
r = aw / ah
r ≥ 源比例 → fit = (src_w, src_w / r)      # 比源更宽：宽度顶满，上下裁
r < 源比例 → fit = (src_h * r, src_h)      # 比源更窄：高度顶满，左右裁

1920×1080 的源：16:9 → 1920×1080   4:3 → 1440×1080   1:1 → 1080×1080   9:16 → 608×1080
视口尺寸 = fit / scale                     # 1× = 该比例下能看到的全部画面
```

三条实测定下来的规则：

1. **倍率上限按像素算，不按比例算**：`max_scale = min(fit_w, fit_h) / 380`
   （视口短边不低于 380 源像素），再夹进 1.0–4.0。1920×1080 下是 2.84×；
   竖屏（608×1080）自然落到 1.60×——再往里推就只是把字放大成马赛克。
   16:9 那套 `MIN_FOCUS_W / MAX_ZOOM` 数字不再参与任何计算。
2. **自动缩放默认只用 2.0×**（`AUTO_MAX_ZOOM`），手动可以拖到 `max_scale`。
   自动直接给满 2.84 会把 1080p 录制的界面糊掉。
3. **换比例不改"看到多少面积"**：`scale ∝ 1/sqrt(fit_w × fit_h)`。4:3 → 9:16 → 4:3
   绕一圈回来倍率与最初一致；按宽度换算会在竖屏里被下限 1.0 钳住，回不来。

画布留空时按取景比例推一个默认值（短边沿用录制短边）：9:16 → 1080×1920。
显式画布永远优先，此时内容区按**取景比例**居中排版、四周留 padding，多出来的部分露背景：

```
画布 1920×1080 + 取景 4:3 + padding 96 → 内容 1184×888 @ (368,96)   # 左右各留 368
画布 1440×1080 + 取景 4:3 + padding 96 → 内容 1184×888 @ (128,96)   # 默认画布，几乎顶满
```

实测（`rec-…133956` 的同一帧 t=4.75s，把"成片内容区"与"源画面按视口裁出来的那一块"逐像素比）：

| 取景 | 画布 | 内容区 | 平均像素差 / p99 |
|---|---|---|---|
| 16:9（跟随录制） | 1920×1080 | 1579×888 | 1.18 / 9 |
| 4:3 | 1440×1080 | 1184×888 | 1.15 / 9 |
| 9:16 | 1080×1920 | 888×1579 | 1.31 / 10 |
| 4:3（4K GPU 管线） | 3840×2160 | 2624×1968 | 0.80 / 9 |

差值来自 BILINEAR 重采样与编码噪声；内容区比例与取景比例的最大偏差是 0.02%（整数像素取整，
例如 9:16 得到 888×1579），内容区外取样到的都是背景色（没有黑边、没有拉伸泄漏）。

### 三份数据的关系（改代码前必须搞清）

```
project.json.settings   ← 用户参数（UI 直接写这里，render.py 也读这里作缺省值）
                        ← 含取景比例 settings.zoom.aspect（空 = 跟随录制分辨率）
zoom.json.aspect        ← 取景比例的副本，渲染器自描述用（命令行改它就等于改取景）
zoom.json.segments      ← 缩放段：用户拖拽改的就是它（中心 / 倍率 / t0 / t1）
zoom.json.frames        ← 派生物：240Hz 弹簧积分后再采样到 60fps 的逐帧视口查表
```

`frames` **从不增量修改**。拖一次焦点框只是改 `segments` 里的 `cx/cy/scale`，然后整条
轨迹重算（12 秒片子 ≈ 2880 步积分，微秒级）。这样手工编辑和自动缩放走的是同一套平滑
逻辑，不会出现"人手拖出来的硬拐点"，也不存在两份互相矛盾的真相。换取景比例同理：只改
`frame_geom` 的 fit 并换算 `scale`，`frames` 整体重算。

`fit`（`autozoom.fit_size`）、画布默认值（`canvas_size`）与内容区排版（`content_rect`）
只有**一份实现**，在 `tools/autozoom.py` 里：编辑器（右栏读数）、CPU 渲染、GPU 渲染
都调它。三处各推一套公式必然漂移——这正是"画布比例"和"取景比例"被混在一起的根源。

undo/redo 用**整体快照**：一份快照 = settings（几个标量）+ segments（通常 1~8 项），
不到 1 KB，深度拷贝代价可忽略。好处是任何编辑天然可撤销，不用为每种操作写逆操作。
上限 64 步；`autozoom.py` 在服务活着时重写了 `zoom.json` 会被探测到（比 mtime），
此时丢历史重新载入——外部工具的结果是新基线。

### 编辑 API（`app/server.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/audio/devices` | dshow 录音设备列表 + 推荐缺省（30 s 缓存） |
| GET | `/api/project?proj=recordings/x.ssproj` | 完整编辑态（含逐帧表、音轨摘要、fit / 倍率范围 / 画布与内容区几何） |
| POST | `/api/settings` | padding / radius / bgFrom / bgTo / canvas / **aspect（取景比例，换比例会连带换算 segments 的 scale）** / audio |
| POST | `/api/zoom/move` | 改某段的中心、倍率，或只改 `t0`/`t1`（拖段两端改时长；越界与穿越邻居都会被钳制） |
| POST | `/api/zoom/add` | 在 t 时刻新建段，默认 1.2 s、1.8×（不超过 `max_scale`） |
| POST | `/api/zoom/delete` | 删段 |
| POST | `/api/zoom/undo` / `redo` | 撤销 / 重做 |

写文件一律 `os.replace` 原子替换（渲染进程随时可能在读），并且在有任务运行时拒绝编辑，
避免和子进程抢同一份 `zoom.json`。

### 与命令行的一致性

界面里没有"私有格式"：它在磁盘上留下的就是 `project.json` + `zoom.json`，你随手跑
`tools/render.py` 出来的结果和界面点「出片」完全一致。反过来，命令行改完文件再刷新页面，
编辑器会自己发现并重新载入。

---

## 6. 音频双轨（P4）

### 为什么不混在录制端

系统声音和麦克风**各起一个 ffmpeg、各落一个 FLAC**，`project.json` 里记两条轨。
录制端混成一轨的话，削波、单轨没声、麦克风爆音都无法在后期补救；分开存之后，
音量 / 静音 / 降噪都只是导出参数，改完重出即可，符合"编辑只改参数"的总原则。

Windows 上系统声音没有原生回环：必须用「立体声混音」（Sound Blaster / Realtek 驱动里
启用）或虚拟声卡（VB-Audio Cable、virtual-audio-capturer）。设备不可用时采集会打印
原因并继续录视频，不会让整次录制失败。

```bash
python tools/ssr_capture.py -o out.ssproj -t 10 --audio auto   # 有设备就录
python -c "import sys;sys.path.insert(0,'tools');import audio;print(audio.list_devices())"
```

### 对齐：每条轨一个锚点

```
audio_file_time = video_time + (videoT0Us - audioT0Us) / 1e6
```

`videoT0Us` 是视频首帧到达时刻，`audioT0Us` 是该轨首包写出时刻，两者同源（QPC 微秒）。
dshow 打开设备约 100 ms，ddagrab 冷启动约 900–1000 ms，所以"同时启动"绝不等于
"同时开始"。渲染时：

- `audioT0Us > videoT0Us`（音频晚到）→ `adelay` 补静音
- `audioT0Us < videoT0Us`（音频早到）→ `-ss` 掐头

`tools/audio.py` 的 `track_chain()` 把这段逻辑收敛成一个函数，分段渲染时传入
`seg_start_s` 就能复用。实测对齐误差：补静音 +5 ms、掐头 +30 ms（AAC 编码器 priming
约占 21 ms）。需要更精确时用 `settings.audio.mic.offsetMs` 手动微调（正数 = 音频更晚，
范围 ±2000 ms），界面上就是「对齐偏移 ms」输入框。

### 降噪与混音（都在导出端）

| 环节 | 实现 |
|---|---|
| 麦克风降噪 | 默认 `afftdn=nf=-25:nr=12` + `highpass=80`；指定 `rnnoiseModel` 且文件存在时改用 `arnndn` |
| 音量 | 每轨 `volume` 0–2，`muted` 单独开关 |
| 混音 | `amix=normalize=0`（保留原始电平）+ `alimiter=limit=0.95` 防削波 |
| 封装 | AAC 192 kbps / 48 kHz / 立体声 |

**RNNoise 需要自备模型**：ffmpeg 有 `arnndn` 滤镜但不带 `.rnnn` 模型文件（模型有版权，
不随 ffmpeg 分发）。把模型路径写进 `settings.audio.mic.rnnoiseModel` 即可启用；留空走
`afftdn`，零外部依赖也能用。两条路径都在同一条 filtergraph 里，改设置重出即可。

`render.py --no-audio` 可跳过音轨做 A/B；`--preview/--start` 会按段裁剪音频，预览与
整片听到的是同一段。分段并行（`--jobs`）遇到音轨会自动降级单进程：每段都要重算
`atrim/adelay`，而并行本来就没有吞吐收益（见 §9）。

### 校验

`tools/verify_proj.py` 新增音频检查：文件存在、时长不短于视频（容差 250 ms）、
采样率 48 kHz、`t0Us` 锚点存在；锚点与视频相差超过 10 s 时只提示核对、不判失败
（设备侧 ADC 缓冲可能真的偏几百毫秒）。示例输出：

```
音频: 2 轨
  system audio-system.flac  11.00s 48000Hz/2ch  t0 +300ms  37KB
  mic    audio-mic.flac     11.00s 48000Hz/2ch  t0 -500ms  30KB
```

---

## 7. 已修的真 bug（都在这份代码里）

1. **`frames.idx` header 错位 2 字节** —— 写 magic(4) + version(2) 后直接写 count，
   而 count 按 offset 8 读，导致帧数永远读错。补 2 字节 padding。
2. **采样线程静默死亡** —— `CURSORINFO.hCursor` 是无符号句柄，值超 `i32` 时
   `struct.pack` 抛异常，线程无声退出，只有 141 条事件就没了。改为按 u32 位模式转换，
   并给采样循环加异常上报。
3. **时间锚点缺失** —— 一开始拿进程启动时刻当视频 t=0，实测偏 937ms。
   改用 `-progress` 首帧到达时刻。
4. **主控时钟错位** —— 主循环按进程启动计时、ffmpeg 按首帧计时，导致事件尾部比视频
   短 327ms。统一到首帧锚点，`-t` 只做宽松兜底。
5. **autozoom 段中心越界** —— 靠近屏幕边缘的点击会生成 `cx=400 @ scale 2`（半宽 480）
   这种段，弹簧从第一帧起就朝画面外加速，只能靠逐帧钳制贴边。改为在段生成时按
   `out_w/(2*scale)` 钳制中心；`--selftest` 现在稳定通过。
6. **缩放被 16:9 锁死** —— 视口尺寸写的是 `src_w/scale × src_h/scale`，也就是取景比例
   恒等于录制分辨率；`MIN_FOCUS_W=640` 配 `MAX_ZOOM=2.0` 这两条又把倍率范围钉死。
   改成 `fit / scale` + `min(fit)/380` 之后，4:3 / 1:1 / 9:16 都能用，且上限按像素算。
7. **自动缩放抓不准焦点** —— 实拍里最刺眼的两个症状，都出自"只看时间不看位置"：
   - `CLUSTER_GAP_MS` 串行聚类把"左上角看一眼 → 右侧停 7 秒 → 右下角看一眼"并成一段，
     框横跨整屏 → 倍率压到 1.0 → 被迟滞整段丢弃：12.6 秒的实拍里**一段缩放都没有**；
   - 段的中心取兴趣点的**加权重心**，合并后是几个点的中间值，谁都不在画面中央
     （旧输出里出现过 `center (884,270)` 这种画面正中、两个兴趣点都在画外的情况）。

   现在：兴趣点判据改成"在一个半径=7% 源宽的小方框里待够 420 ms"（读字时手抖 200 px/s
   也能识别），两端高速样本剔除（刚到达/刚离开的过渡不参与定框）；聚类必须**时间近且
   位置近**；段的中心 = 兴趣框的中心，倍率 = 框刚好塞满视口；视口重叠的段合并，
   不重叠但挨得近的段桥接（不回弹到 1×）。同一批实拍的前后对比：

   | 录制 | 中心误差 中位/p90 | 光标在视口内 | 倍率反转 |
   |---|---|---|---|
   | rec-…114144（12.6 s） | 0.40 / 2.75 → **0.29 / 1.42** | 88.4% → **100%** | 2 → **0** |
   | rec-…133956（9.1 s） | 0.78 / 1.66 → **0.50 / 1.31** | 100% → 100% | 5 → **0** |
   | rec-…105010（4.4 s） | 0.59 / 0.59 → **0.11 / 0.11** | 100% → 100% | 1 → **0** |

   误差单位是"视口短边的一半"，0 = 光标正中，1 = 贴到视口边。剩下的小数是**贴边钳制**
   的下限：人在屏幕角落时，视口再对中就出画了。`--selftest` 现在把这条也写成断言
   （合成场景：中位 0.06、覆盖率 100%）。
8. **改完 UI 刷新还是旧页面** —— 静态文件没发 `Cache-Control`，浏览器缓存住 `index.html`，
   改完代码点刷新看不到变化。`/` 与 `/static/` 现在一律 `no-cache, no-store`。

---

## 8. 已知限制（不是 bug，是设计边界）

- **编辑器预览的是「原始画面 + 焦点框」，不是实时合成结果**：浏览器没法 60fps 跑
  crop+LANCZOS+阴影+圆角这条 PIL 管线，所以编辑期只给出视口框（这就是渲染器将来裁切的
  那块）。看真实效果要出片，或用 `render.py --preview 60` 抽 1 秒。真·实时合成预览需要
  GPU 管线（wgpu/WebGL），不在 P3 范围内。取景比例与画布不一致时，右栏的
  「画布 W×H · 内容 W×H（左右各留 N px）」就是它的数值版：内容区比例 = 取景比例，
  多出来的部分露背景。
- **竖屏取景的倍率上限天生低**：9:16 的视口在 1080p 源上最宽只有 608 px，按"短边 ≥ 380 px"
  算只能到 1.6×。这不是限制没做开，而是再推就是纯像素放大。
- **同一处停留里的缓慢移动不跟焦**：一段之内视口是固定的（这正是"不像机器"的来源），
  人在一段里边读边挪时不追；需要时把那段拆成两段。
- **编辑与渲染互斥**：有任务在跑时编辑接口返回 409，避免两个进程抢同一份 `zoom.json`。
- **scrub 由浏览器原生 `<video>` 承接**：1080p HEVC + 2s 关键帧间隔下拖动跟手，大跨度
  跳转会命中关键帧重解码，停顿在毫秒级；要精确到帧用 `← →`。
- **Windows 10 上 WGC 必然带捕获边框**：`GraphicsCaptureSession.IsBorderRequired`
  是 Win11 22H2 / SDK 22621 才有的 API。所以 P0 走 DDA（无边框，但只能整屏）。
  单窗口录制要么接受边框+裁边，要么上 Win11。
- **VFR 下 `-t` 不可靠**：静止画面没有帧就没有时间推进。主控必须用墙钟 + `q`。
- **`SetCursorPos` 在本机返回 0**：会话禁止输入注入，所以真实轨迹只能靠人手，
  golden 轨迹用 `make_synthetic_events.py` 合成。
- 尾部 <300ms 的光标空档由渲染层「上一帧延长」填充。
- **音频采集依赖 Windows dshow 设备**：系统声音必须先在驱动里启用「立体声混音」或装
  虚拟声卡；麦克风就是普通录音设备。设备不可用时只录视频，不会中断。
  本开发机（无音频硬件的会话）无法验证真实设备采集，混音/对齐链路用合成音频验证。
- **音频对齐精度受首包报告粒度限制**：`-progress` 20 ms 一报，加上声卡 ADC 缓冲，
  锚点误差在 ±30 ms 量级；口型严格同步需要 `offsetMs` 手动微调。
- **RNNoise 不随包分发**：`arnndn` 需要用户自备 `.rnnn` 模型；缺省走内置 `afftdn`。
- **GPU 管线的背景是纯色，没有渐变与阴影，也不画点击脉冲**（`--pipeline gpu`）：
  libplacebo 只能填一个 `fillcolor`，渐变背景和 4K 高斯阴影要么再做一次 4K 合成
  （实测 +60~85 ms，性能全赔进去），要么就丢掉。所以 `auto` 只在画布 >4 MP
  （4K，CPU 路径本来已慢到 0.06×）时自动选 GPU，1080p 仍走 CPU 的全保真路径。
  内容区与 CPU 路径逐像素接近（同尺寸裁剪后 PSNR 37 dB，差值均值 1.8/255），
  差别集中在光标边缘与背景。
- **动态模糊只在 CPU 路径实现**：GPU 上没有便宜的等价物（`tmix` 是按帧混合，
  会给出双影而不是方向模糊）。4K + 动态模糊请用 `--pipeline cpu`，其余情况
  1080p 的 CPU 路径 + 模糊只多 6 ms/帧。
- **4K CPU 合成只有 0.06× 实时**：解码、PIL resize、raw 缓冲拷贝都随像素数线性增长
  （详见 §9.4）。4K60 硬编本身达标（0.98×）。GPU 管线把它提到 0.33×，
  仍未达到 0.8×：单块 90 帧的稳态是 ~32 ms/帧，其余时间花在每块一个
  ffmpeg 进程的启动上（cuda context + Vulkan 设备 + NVENC 初始化，约 1.4 s/块）。
  要再快只能换「零拷贝 + 单进程内的时间轴分段」，那是另一套架构。
- **4K 下 `--jobs` 自动降级单进程**：每路 4K 要 ~300 MB（raw 管道 + PIL 缓冲），
  本机 7.4 GB 内存上 2 路并发直接 `Cannot allocate memory`。GPU 管线自带分块，
  不需要 `--jobs`。
- **安装包未签名**：`dist/screen-studio.zip` 解压即可运行，但首次双击 exe 会被
  SmartScreen 拦一次（「更多信息 → 仍要运行」）。签名要证书，不在本工程范围内。
  包体大是因为内置了完整 ffmpeg/ffprobe（各 ~213 MB，含全部硬件编码器）；
  不想要就用 `build_dist.py --no-ffmpeg`，要求目标机 PATH 里有 ffmpeg。
- **桌面窗口依赖系统 WebView2**：Win11 与装了新版 Edge 的 Win10 自带；没有时装一次
  （`WebView2 依赖说明.md` 里有链接），或者直接用 `浏览器模式.cmd`。源码运行还需要
  `pip install pywebview`——装不上不影响浏览器模式。
- 未做：HDR、窗口级录制、GPU 纹理零拷贝、GPU 侧动态模糊。

---

## 9. 路线图

| 阶段 | 内容 | 出口标准 |
|---|---|---|
| **P0** ✅ | 采集 + 事件 + 帧索引 + 项目格式 | 能录 1080p60 并校验回放 |
| **P1** ✅ | 合成渲染：渐变背景 / 抗锯齿圆角 / 高斯阴影 / 缩放采样 + NVENC 导出 | 像素级校验通过（圆角外露背景、阴影压暗、视口不越界） |
| **P2** ✅ | autozoom：兴趣点 → 段生成 → 迟滞 → 临界阻尼弹簧；`--selftest` 断言零过冲 | 合成场景 5 段、焦点误差中位 0.06（视口短边为单位）、光标 100% 在视口内、无越界 |
| **P3** ✅ | 编辑器：本地服务 + 单文件 Web UI（录制 / scrub / 拖焦点框 / 拖段两端改时长 / 取景比例 / undo-redo / 参数落盘 / 出片） | 焦点框可拖、比例与画布互不影响、参数刷新不丢、撤销可逆 |
| **P4** ✅ | 音频双轨（采集 / 对齐 / 混音 / 降噪）+ 4K 硬编导出 | 4K60 硬编 0.98× 实时 ✅；4K 端到端合成 0.11×（未达 0.8×，需 GPU 合成） |
| **P5** ✅ | GPU 合成管线（4K）、动态模糊、免安装分发包、桌面窗口（pywebview + WebView2） | 4K 合成 0.06× → **0.33×（5.9×）** ✅；模糊静止帧逐位相同 ✅；打包版自检通过 ✅；录制中点 X 退出 2.8 s 无孤儿进程 ✅ |
| P6 | 实时合成预览（GPU 预览）、背景库、崩溃恢复、签名 | 可发给 10 个用户 |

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

### 4K 链路实测（P4）

源素材用 `testsrc2=3840x2160@60` 生成，项目 `virtualScreen` 设为 4K，走完整
「解码 → 视图裁剪/缩放 → 圆角/阴影/背景 → NVENC」链路：

| 场景 | 结果 |
|---|---|
| 4K60 采集式硬编（`-re`，600 帧 / 10 s） | **58.8 fps ≈ 0.98× 实时，0 丢帧** |
| 4K60 NVENC 编码吞吐（不含采集） | 59.1 fps（300 帧 / 5.07 s） |
| 4K 源 → 4K 输出（179 帧 / 2.99 s） | 27.8 s ≈ **6.45 fps（0.11× 实时）** |
| 1080p 源 → 4K 输出（60 帧） | 12.1 s ≈ 0.083× 实时 |
| 4K 单帧拆解（单线程） | 解码 57.0 + `fromarray` 42.8 + crop/resize 93.8 + 合成 29.5 + `tobytes` 9.0 ≈ **232 ms** |

结论：

1. **硬编达标**：NVENC 在 4K60 上能稳定跑到 1.0× 左右，采集链路不会因为编码掉帧。
2. **合成不达标**：4K 是 1080p 的 4 倍像素，PIL 的 resize / 缓冲拷贝 / `fromarray`
   全部线性变慢，42 ms → 232 ms，端到端只剩 0.11×。0.8× 实时（≈21 ms/帧）
   在 CPU 管线上不可能达到，必须把合成搬到 GPU（P5）。
3. **4K 下并行无意义且会 OOM**：每路 4K raw 管道 + PIL 上下文约 300 MB，本机
   7.4 GB 内存上 2 路并发就 `Cannot allocate memory`。`render.py` 在输出 >4 MP 时
   自动降级单进程，不再尝试分段。
4. 4K 采集本身无法在本机验证（显示器只有 1080p）；4K 解码/合成/编码链路用
   合成 4K 源验证通过，代码不依赖录制分辨率。

### P5：GPU 管线与动态模糊实测

同一份 4K 项目（`testsrc2` 源 3840×2160、599 帧、画布 3840×2160、内容 3499×1968），
CPU 与 GPU 两条路径对跑（每组连跑取最好值；本机 GPU/CPU 时钟抖动约 ±20%，
单次测量不可信，所以 1080p 的模糊对比是交替跑 3 轮取最小）：

| 配置 | 耗时 | ms/帧 | × 实时 | 相对 CPU |
|---|---|---|---|---|
| 1080p / CPU（1579×888 内容） | 23.7 s / 623 帧 | 38 | 0.44× | 1.00× |
| 1080p / CPU + 模糊 1.0（单线程，240 帧） | 12.7 s | 53 | 0.38× | — |
| 1080p / GPU | 18.6 s / 623 帧 | 30 | 0.56× | 1.3× |
| **4K / CPU** | 54.0 s / 180 帧 | **300** | **0.06×** | 1.00× |
| **4K / GPU** | 30.3 s / 599 帧 | **50.5** | **0.33×** | **5.9×** |

动态模糊（交替 A/B，各 3 轮取最小，240 帧、单线程）：无模糊 **47.1 ms/帧**、
强度 1.0 **53.1 ms/帧**，**+6.0 ms（+12.7%）**。逐帧 PSNR 对比证明它只在视口移动的
帧上生效：静止段的帧与不开模糊**逐位相同**（PSNR = inf），运动段中位 52 dB、
最低 28 dB。

GPU 管线为什么是这个数（每块 90 帧一个进程）：

| 环节 | 实测 |
|---|---|
| cuda 解码 + `hwdownload`（nv12） | 5.5 ms |
| 光标 `overlay`（源图空间，动态 xy） | +1.3 ms（**`format=yuv420`；`format=auto` 会 +20 ms**） |
| libplacebo（逐帧裁剪/缩放/定位/圆角/纯色底） | ~25 ms |
| NVENC 4K 编码 | 9.5 ms |
| 每块固定启动开销 | 约 1.4 s（90 帧摊 15 ms/帧） |

四条踩过的坑，别再重复：

1. **逐帧表达式有深度上限**：libplacebo 的 `crop_*/pos_*` 是 T 标记选项，可以按帧求值，
   但 AVExpr 的 `if()` 嵌套深度上限在 96~127 之间（实测 95 层通过、109 层
   `Invalid argument`），所以一块最多 90 帧，用 `if(lt(t,(k+0.5)/60),...)` 的链查表。
2. **表达式里的逗号必须单引号包住**，否则 filtergraph 把它当滤镜分隔符。
   整张图写进 `.graph` 再 `-filter_complex_script`，比在命令行里叠转义可靠。
3. **`overlay` 的 `format` 一定要显式写 `yuv420`**：默认 `auto` 会把整帧转成 rgba
   再覆盖，4K 上从 45 ms 掉到 65 ms。
4. **`libplacebo` 收不了 CUDA 帧**（CUDA↔Vulkan hwmap 未实现，报 `-40`），
   所以必须 `hwdownload` 到系统内存再进 Vulkan —— 这 12 MB 的往返就是那 25 ms 的
   主要来源；`extra_opts` 里换缩放算法 / 关抖动只值 2 ms。

对照实验（说明为什么必须走 libplacebo）：`scale_cuda + NVENC` 的纯 CUDA 底线是
**15.5 ms/帧（64 fps，1.07× 实时）**，但它给不了圆角、定位和纯色底——圆角在 ffmpeg
里只有 libplacebo 能画。所以这不是「没优化」，而是「保视觉还是保速度」的取舍：
4K 默认用 GPU（0.33× 且观感差异已在 §8 列明），要逐位一致就用 `--pipeline cpu`。

`_probe/` 里的原型脚本（`bench_lp*.py`、`gpu_proto*.py`、`gpu_expr_test.py`、
`gpu_cur_test.py`、`gpu_gap.py`）留作复现，不入库。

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

## 10. 许可

MIT
