//! ssr-record —— P0 录制 CLI。
//!
//! 跑通链路：采集（ffmpeg ddagrab）→ 中间件（HEVC high bitrate）
//!          + 事件流（125Hz 光标 / 60Hz 按键）→ frames.idx + project.json。
//!
//! 用法：
//!   ssr-record --out out.ssproj --display 0 --seconds 10
//!   ssr-record --out out.ssproj --display 0            # 回车停止
//!   ssr-record --encoder libx265 --out out.ssproj --seconds 5
//!   ssr-record --inspect out.ssproj                    # 校验产物

use std::io::{self, BufRead};
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use ssr_capture::{
    build_args, probe_frame_index, read_index, select_encoder, write_index, CaptureConfig,
    CaptureProcess, Encoder, RecordingDir, Target,
};
use ssr_events::{
    enable_per_monitor_dpi_awareness, virtual_screen, ButtonTracker, Event, EventReader, EventWriter,
    SamplerHandle,
};

// ---------------------------------------------------------------------------
// 参数
// ---------------------------------------------------------------------------

struct Args {
    out: PathBuf,
    target: Target,
    fps: u32,
    seconds: Option<f64>,
    encoder: Encoder,
    encoder_auto: bool,
    ffmpeg: String,
    ffprobe: String,
    no_events: bool,
    inspect: Option<PathBuf>,
}

impl Default for Args {
    fn default() -> Self {
        Self {
            out: PathBuf::from("recording.ssproj"),
            target: Target::Display { index: 0 },
            fps: 60,
            seconds: None,
            encoder: Encoder::HevcNvenc { qp: 18 },
            encoder_auto: true,
            ffmpeg: "ffmpeg".into(),
            ffprobe: "ffprobe".into(),
            no_events: false,
            inspect: None,
        }
    }
}

fn parse_args() -> Result<Args, String> {
    let mut a = Args::default();
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let mut i = 0;
    while i < argv.len() {
        let key = argv[i].as_str();
        let next = |i: &mut usize| -> Result<String, String> {
            *i += 1;
            argv.get(*i)
                .cloned()
                .ok_or_else(|| format!("missing value for {}", argv[*i - 1]))
        };
        match key {
            "--out" | "-o" => a.out = PathBuf::from(next(&mut i)?),
            "--display" | "-d" => {
                let v = next(&mut i)?;
                a.target = Target::Display {
                    index: v.parse().map_err(|_| "bad --display".to_string())?,
                };
            }
            "--window" | "-w" => a.target = Target::Window { title: next(&mut i)? },
            "--region" => {
                let v = next(&mut i)?;
                let p: Vec<i32> = v
                    .split(',')
                    .map(|s| s.trim().parse::<i32>())
                    .collect::<Result<_, _>>()
                    .map_err(|_| "bad --region, want x,y,w,h".to_string())?;
                if p.len() != 4 {
                    return Err("bad --region, want x,y,w,h".into());
                }
                a.target = Target::Region {
                    x: p[0],
                    y: p[1],
                    w: p[2] as u32,
                    h: p[3] as u32,
                };
            }
            "--fps" => a.fps = next(&mut i)?.parse().map_err(|_| "bad --fps")?,
            "--seconds" | "-t" => {
                a.seconds = Some(next(&mut i)?.parse().map_err(|_| "bad --seconds")?)
            }
            "--qp" => {
                let qp: u8 = next(&mut i)?.parse().map_err(|_| "bad --qp")?;
                a.encoder = match a.encoder {
                    Encoder::HevcNvenc { .. } => Encoder::HevcNvenc { qp },
                    Encoder::H264Nvenc { .. } => Encoder::H264Nvenc { qp },
                    Encoder::H264Amf { .. } => Encoder::H264Amf { qp },
                    // 软编用 crf，--qp 不生效
                    other => other,
                };
            }
            "--encoder" | "-e" => {
                let v = next(&mut i)?;
                if v == "auto" {
                    // 不能 continue：会跳过循环末尾的 i += 1，导致死循环
                    a.encoder_auto = true;
                } else {
                    a.encoder_auto = false;
                    a.encoder = match v.as_str() {
                        "hevc_nvenc" => Encoder::HevcNvenc { qp: 18 },
                        "h264_nvenc" => Encoder::H264Nvenc { qp: 18 },
                        "h264_amf" => Encoder::H264Amf { qp: 18 },
                        "hevc_amf" => Encoder::HevcAmf { qp: 18 },
                        "hevc_qsv" => Encoder::HevcQsv { qp: 18 },
                        "libx265" => Encoder::Libx265 { crf: 14 },
                        "libx264" => Encoder::Libx264 { crf: 14 },
                        other => return Err(format!("unknown encoder {other}")),
                    };
                }
            }
            "--ffmpeg" => a.ffmpeg = next(&mut i)?,
            "--ffprobe" => a.ffprobe = next(&mut i)?,
            "--no-events" => a.no_events = true,
            "--inspect" => a.inspect = Some(PathBuf::from(next(&mut i)?)),
            "-h" | "--help" => {
                print_help();
                std::process::exit(0);
            }
            other => return Err(format!("unknown arg {other}")),
        }
        i += 1;
    }
    Ok(a)
}

fn print_help() {
    println!(
        "\
ssr-record 0.1.0 —— P0 录制器（ffmpeg ddagrab 后端）

  -o, --out <dir.ssproj>     输出项目目录（默认 recording.ssproj）
  -d, --display <idx>        录制显示器（默认 0，Desktop Duplication，无捕获边框）
  -w, --window <title>       录制窗口（gdigrab，P0 仅占位）
      --region x,y,w,h       录制区域（gdigrab）
      --fps <n>              采集帧率（默认 60）
  -t, --seconds <n>          录制时长；省略则按回车停止
  -e, --encoder <name>       hevc_nvenc | h264_nvenc | h264_amf | libx265 | libx264
      --qp <n>               硬编码量化值（默认 18，越小越接近无损）
      --no-events            不采集光标/按键事件
      --inspect <dir.ssproj> 校验并打印已有项目产物
  -h, --help                 显示本帮助
"
    );
}

// ---------------------------------------------------------------------------
// JSON（零依赖手写）
// ---------------------------------------------------------------------------

fn json_esc(s: &str) -> String {
    let mut o = String::with_capacity(s.len() + 2);
    for c in s.chars() {
        match c {
            '"' => o.push_str("\\\""),
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            '\r' => o.push_str("\\r"),
            '\t' => o.push_str("\\t"),
            c if (c as u32) < 0x20 => o.push_str(&format!("\\u{:04x}", c as u32)),
            c => o.push(c),
        }
    }
    o
}

fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn write_project_json(
    dir: &RecordingDir,
    id: &str,
    target: &Target,
    enc: Encoder,
    frame_count: usize,
    duration_us: i64,
    event_count: u64,
    screen: (i32, i32, u32, u32),
    capture_start_us: i64,
    video_t0_us: i64,
    events_t0_us: i64,
) -> io::Result<()> {
    let video = format!("media/{id}/video.mkv");
    let index = format!("media/{id}/frames.idx");
    let events = format!("media/{id}/events.bin");
    let kind = match target {
        Target::Display { .. } => "display",
        Target::Window { .. } => "window",
        Target::Region { .. } => "region",
    };
    let label = target.label();
    let json = format!(
        r##"{{
  "schemaVersion": 1,
  "createdUnix": {created},
  "recordings": [
    {{
      "id": "{id}",
      "source": {{
        "kind": "{kind}",
        "label": "{label}",
        "virtualScreen": {{ "x": {sx}, "y": {sy}, "w": {sw}, "h": {sh} }},
        "dpr": 1.0
      }},
      "encoder": "{enc}",
      "clock": "qpc",
      "captureStartUs": {csu},
      "videoT0Us": {vt0},
      "eventsT0Us": {et0},
      "frameCount": {fc},
      "durationUs": {dur},
      "eventCount": {ec},
      "media": {{
        "video": "{video}",
        "index": "{index}",
        "events": "{events}"
      }}
    }}
  ],
  "settings": {{
    "padding": 96,
    "radius": 24,
    "background": {{ "kind": "gradient", "from": "#1a1a2e", "to": "#0f3460", "blur": 32 }},
    "shadow": {{ "opacity": 0.35, "blur": 48, "y": 24 }},
    "cursor": {{ "style": "auto", "smooth": true, "clickPulse": true }},
    "motionBlur": false
  }}
}}
"##,
        created = unix_now(),
        id = json_esc(id),
        kind = kind,
        label = json_esc(&label),
        sx = screen.0,
        sy = screen.1,
        sw = screen.2,
        sh = screen.3,
        enc = enc.name(),
        csu = capture_start_us,
        vt0 = video_t0_us,
        et0 = events_t0_us,
        fc = frame_count,
        dur = duration_us,
        ec = event_count,
        video = video,
        index = index,
        events = events,
    );
    std::fs::write(dir.root.join("project.json"), json)
}

// ---------------------------------------------------------------------------
// 录制
// ---------------------------------------------------------------------------

fn run_record(args: Args) -> Result<(), String> {
    enable_per_monitor_dpi_awareness();
    let screen = virtual_screen();
    if screen.2 <= 0 || screen.3 <= 0 {
        eprintln!("warn: 虚拟桌面尺寸异常 {:?}，继续尝试", screen);
    }

    let id = format!("r{}", unix_now());
    let dir = RecordingDir::create(&args.out, &id).map_err(|e| e.to_string())?;
    let video = dir.video();
    let events_path = dir.events();

    // --- 事件采集：两路采样线程共享同一个 writer，按钮 tracker 必须常驻否则检测不到边沿 ---
    let writer = if args.no_events {
        None
    } else {
        Some(Arc::new(Mutex::new(
            EventWriter::create(
                &events_path,
                (screen.0, screen.1, screen.2 as u32, screen.3 as u32),
            )
            .map_err(|e| e.to_string())?,
        )))
    };

    // 事件流起点，写进 project.json 作为对齐参照
    let events_t0: i64 = writer
        .as_ref()
        .and_then(|w| w.lock().ok().map(|g| g.t0_us()))
        .unwrap_or(0);

    let mut samplers: Vec<SamplerHandle> = Vec::new();
    if let Some(w) = &writer {
        // 光标 125Hz：覆盖 60fps 输出的时间重映射
        let wc = Arc::clone(w);
        samplers.push(ssr_events::spawn_sampler(125, move |s| {
            let mut g = match wc.lock() {
                Ok(g) => g,
                Err(p) => p.into_inner(),
            };
            let _ = g.push(Event::Cursor(s));
        }));

        // 按键 60Hz：与光标解耦，避免 GetAsyncKeyState 拖慢采样节奏
        let wb = Arc::clone(w);
        let mut tracker = ButtonTracker::new();
        samplers.push(ssr_events::spawn_sampler(60, move |s| {
            let mut g = match wb.lock() {
                Ok(g) => g,
                Err(p) => p.into_inner(),
            };
            for (button, down) in tracker.poll() {
                let _ = g.push(Event::Button {
                    t_us: s.t_us,
                    button,
                    down,
                    x: s.x,
                    y: s.y,
                });
            }
        }));
    }

    // --- ffmpeg ---
    let encoder = if args.encoder_auto {
        select_encoder("auto", Path::new(&args.ffmpeg))
            .map_err(|e| format!("编码器探测失败: {e}"))?
    } else {
        args.encoder
    };

    let mut cfg = CaptureConfig::new(&video);
    cfg.target = args.target.clone();
    cfg.fps = args.fps;
    cfg.encoder = encoder;
    cfg.ffmpeg = PathBuf::from(&args.ffmpeg);
    cfg.seconds = args.seconds;
    cfg.draw_mouse = false;

    let cmdline = format!(
        "{} {}",
        args.ffmpeg,
        build_args(&cfg)
            .iter()
            .map(|s| if s.contains(' ') {
                format!("\"{s}\"")
            } else {
                s.clone()
            })
            .collect::<Vec<_>>()
            .join(" ")
    );
    println!("采集: {}", cfg.target.label());
    println!("编码: {}  fps={}  → {}", encoder.name(), args.fps, video.display());
    println!("命令: {cmdline}");
    println!("开始录制…… ({} )", match args.seconds {
        Some(s) => format!("{s} 秒后自动停止"),
        None => "按回车停止".into(),
    });

    let t_start = Instant::now();
    // 事件时钟锚点：video_pts_us = event_t_us - capture_start_us
    let capture_start_us = ssr_events::now_us();
    let mut proc = CaptureProcess::spawn(&cfg).map_err(|e| format!("ffmpeg 启动失败: {e}"))?;

    // 停止条件：时长 / 回车 / ffmpeg 自己退出
    let (tx, rx) = mpsc::channel::<()>();
    if args.seconds.is_none() {
        thread::spawn(move || {
            let mut line = String::new();
            let _ = io::stdin().lock().read_line(&mut line);
            let _ = tx.send(());
        });
    }
    let deadline = args.seconds.map(|s| t_start + Duration::from_secs_f64(s));
    let mut ffmpeg_exited = false;
    loop {
        if let Ok(_) = rx.try_recv() {
            break;
        }
        if let Some(d) = deadline {
            if Instant::now() >= d {
                break;
            }
        }
        match proc.try_wait() {
            Ok(Some(_)) => {
                ffmpeg_exited = true;
                break;
            }
            _ => {}
        }
        thread::sleep(Duration::from_millis(50));
    }

    if !ffmpeg_exited {
        let _ = proc.stop();
        let waited = Instant::now();
        loop {
            match proc.try_wait() {
                Ok(Some(_)) => break,
                _ => {
                    if waited.elapsed() > Duration::from_secs(8) {
                        eprintln!("warn: ffmpeg 未在 8s 内退出，强制终止");
                        let _ = proc.kill();
                        break;
                    }
                    thread::sleep(Duration::from_millis(50));
                }
            }
        }
    }

    for s in samplers {
        s.stop();
    }
    if let Some(w) = &writer {
        if let Ok(mut g) = w.lock() {
            let _ = g.flush();
        }
    }

    if !video.exists() {
        return Err("ffmpeg 未生成视频文件".into());
    }
    let size = std::fs::metadata(&video).map(|m| m.len()).unwrap_or(0);
    if size == 0 {
        return Err("视频文件为空，采集很可能失败".into());
    }

    // --- 帧索引 ---
    let frames = probe_frame_index(&video, Path::new(&args.ffprobe))
        .map_err(|e| format!("ffprobe 解析失败: {e}"))?;
    write_index(&dir.index(), &frames).map_err(|e| e.to_string())?;
    let duration_us = frames
        .last()
        .map(|f| f.pts_us + f.dur_us - frames[0].pts_us)
        .unwrap_or(0);

    let event_count = if args.no_events {
        0
    } else {
        EventReader::open(&events_path).map(|r| r.len()).unwrap_or(0)
    };

    write_project_json(
        &dir,
        &id,
        &args.target,
        encoder,
        frames.len(),
        duration_us,
        event_count,
        (screen.0, screen.1, screen.2 as u32, screen.3 as u32),
        capture_start_us,
        proc.video_t0_us(),
        events_t0,
    )
    .map_err(|e| e.to_string())?;

    println!();
    println!("完成 → {}", dir.root.display());
    println!(
        "  视频   {}  ({:.1} MiB)",
        video.display(),
        size as f64 / 1048576.0
    );
    println!("  帧数   {}  ({:.2} s)", frames.len(), duration_us as f64 / 1e6);
    println!(
        "  实际帧率 {:.2} fps",
        frames.len() as f64 / (duration_us as f64 / 1e6).max(0.001)
    );
    println!("  事件   {event_count} 条");
    Ok(())
}

// ---------------------------------------------------------------------------
// 校验
// ---------------------------------------------------------------------------

fn run_inspect(path: &Path) -> Result<(), String> {
    let proj = path.join("project.json");
    if !proj.exists() {
        return Err(format!("{} 不存在（不是 .ssproj 目录？）", proj.display()));
    }
    println!("project.json 存在，{} 字节", std::fs::metadata(&proj).unwrap().len());
    let media = path.join("media");
    let mut found = 0;
    if let Ok(rd) = std::fs::read_dir(&media) {
        for e in rd.flatten() {
            if !e.file_type().map(|t| t.is_dir()).unwrap_or(false) {
                continue;
            }
            found += 1;
            let d = e.path();
            let idx = d.join("frames.idx");
            let ev = d.join("events.bin");
            println!("\n[{}]", d.file_name().unwrap().to_string_lossy());
            match read_index(&idx) {
                Ok(frames) => {
                    let dur = frames
                        .last()
                        .map(|f| f.pts_us + f.dur_us)
                        .unwrap_or(0) as f64
                        / 1e6;
                    let keys = frames.iter().filter(|f| f.keyframe).count();
                    // 帧间隔统计：检验 VFR 与丢帧
                    let mut gaps: Vec<i64> = frames
                        .windows(2)
                        .map(|w| w[1].pts_us - w[0].pts_us)
                        .collect();
                    gaps.sort_unstable();
                    let med = gaps.get(gaps.len() / 2).copied().unwrap_or(0);
                    let max = gaps.last().copied().unwrap_or(0);
                    println!(
                        "  帧数 {}  时长 {:.2}s  关键帧 {}  帧间隔 中位 {}us 最大 {}us",
                        frames.len(),
                        dur,
                        keys,
                        med,
                        max
                    );
                }
                Err(e) => println!("  frames.idx 读取失败: {e}"),
            }
            match EventReader::open(&ev) {
                Ok(mut r) => match r.read_all() {
                    Ok(evs) => {
                        let cursors = evs
                            .iter()
                            .filter(|e| matches!(e, Event::Cursor(_)))
                            .count();
                        let buttons = evs
                            .iter()
                            .filter(|e| matches!(e, Event::Button { .. }))
                            .count();
                        let span = evs.first().map(|e| e.t_us()).unwrap_or(0);
                        let span_end = evs.last().map(|e| e.t_us()).unwrap_or(0);
                        println!(
                            "  事件 {} 条（光标 {} / 按键 {}），跨度 {:.2}s，采样率 {:.1} Hz",
                            evs.len(),
                            cursors,
                            buttons,
                            (span_end - span) as f64 / 1e6,
                            cursors as f64 / ((span_end - span) as f64 / 1e6).max(0.001)
                        );
                    }
                    Err(e) => println!("  events.bin 解析失败: {e}"),
                },
                Err(e) => println!("  events.bin 打开失败: {e}"),
            }
        }
    }
    if found == 0 {
        return Err("media/ 下没有录制目录".into());
    }
    Ok(())
}

// ---------------------------------------------------------------------------

fn main() {
    let args = match parse_args() {
        Ok(a) => a,
        Err(e) => {
            eprintln!("参数错误: {e}\n用 --help 查看用法");
            std::process::exit(2);
        }
    };
    let r = match args.inspect.clone() {
        Some(p) => run_inspect(&p),
        None => run_record(args),
    };
    if let Err(e) = r {
        eprintln!("失败: {e}");
        std::process::exit(1);
    }
}
