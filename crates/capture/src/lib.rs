//! ssr-capture —— P0 采集编排层。
//!
//! P0 阶段的策略：**用 ffmpeg 而不是自己写 WGC**。
//!
//! 原因（不是偷懒）：本机 Windows 10 19045 上
//! `GraphicsCaptureSession.IsBorderRequired` 不存在（Win11 22H2 / SDK 22621 才有），
//! 意味着 WGC 必然带 1~2px 捕获边框且无法关闭；而 Desktop Duplication 无边框。
//! ffmpeg 的 `ddagrab` 正是 DDA 的成熟实现，可以先把
//! "采集 → 高码率中间件 → 可回放" 这条链路验证到底，再决定 P1 是否替换为
//! 自写 WGC（WGC 的唯一优势是单窗口录制）。
//!
//! 本 crate 负责：命令行构造、子进程生命周期、帧索引生成。
//! 后续 WGC 实现只需在 `CaptureBackend` 后追加一个 impl，不动上层。

use std::fs;
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::Arc;
use std::thread;

use ssr_events::EventWriter;

// ---------------------------------------------------------------------------
// 编码器探测
// ---------------------------------------------------------------------------

/// 候选顺序：先硬编（快），再软编（慢但一定能用）。
/// 目标机 RX 6750 GRE（RDNA2）没有 NVENC，只有 hevc_amf / h264_amf；
/// 且 RDNA2 不支持 AV1 编码，所以候选里不出现 av1_amf。
pub const ENCODER_CANDIDATES: [&str; 6] = [
    "hevc_nvenc", "hevc_amf", "h264_amf", "hevc_qsv", "libx265", "libx264",
];

const SOFT_SRC: [&str; 4] = ["-f", "lavfi", "-i", "testsrc2=d=0.1:s=256x144:r=15"];
const CAP_SRC: [&str; 8] = [
    "-f", "lavfi", "-i", "ddagrab=output_idx=0:framerate=30",
    "-vf", "hwdownload,format=bgra,format=yuv420p", "-frames:v", "10",
];

fn try_encode(src: &[&str], enc: &Encoder, ffmpeg: &Path) -> bool {
    let mut cmd = Command::new(ffmpeg);
    cmd.args(["-hide_banner", "-v", "error", "-nostdin"]);
    cmd.args(src);
    cmd.args(enc.args());
    cmd.args(["-pix_fmt", "yuv420p", "-f", "matroska", "-"]);
    match cmd.output() {
        Ok(o) => o.status.success() && o.stdout.len() > 512,
        Err(_) => false,
    }
}

/// 真的编码一段来判断可用性。两个坑：
/// 1. 不能用 `-f null -`：null muxer 对部分硬编会报 "Nothing was written"，
///    造成假阴性；必须走真封装。
/// 2. AMF 对软件帧（testsrc2）会拒绝初始化，但对 D3D11 硬件帧正常 →
///    AMF 类编码器在软帧失败后必须用 ddagrab 路径复验。
pub fn probe_encoder(name: &str, ffmpeg: &Path) -> bool {
    let enc = match Encoder::from_name(name, 25) {
        Some(e) => e,
        None => return false,
    };
    if try_encode(&SOFT_SRC, &enc, ffmpeg) {
        return true;
    }
    if name.ends_with("_amf") {
        return try_encode(&CAP_SRC, &enc, ffmpeg);
    }
    false
}

/// 选第一个真正可用的编码器。prefer 不是 auto 时优先试它。
pub fn select_encoder(prefer: &str, ffmpeg: &Path) -> io::Result<Encoder> {
    let mut cands: Vec<&str> = ENCODER_CANDIDATES.to_vec();
    if !prefer.is_empty() && prefer != "auto" {
        cands.retain(|c| *c != prefer);
        cands.insert(0, prefer);
    }
    for name in cands {
        if probe_encoder(name, ffmpeg) {
            if let Some(e) = Encoder::from_name(name, 18) {
                return Ok(e);
            }
        }
    }
    Err(io::Error::new(
        io::ErrorKind::NotFound,
        "no usable video encoder (tried all candidates)",
    ))
}

// ---------------------------------------------------------------------------
// 配置
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Target {
    /// 整块显示器（Desktop Duplication，无捕获边框）。
    Display { index: u32 },
    /// 单个窗口（gdigrab，有边框且帧率不稳，P0 仅作能力占位）。
    Window { title: String },
    /// 屏幕区域（gdigrab）。
    Region {
        x: i32,
        y: i32,
        w: u32,
        h: u32,
    },
}

impl Target {
    pub fn label(&self) -> String {
        match self {
            Target::Display { index } => format!("display:{index}"),
            Target::Window { title } => format!("window:{title}"),
            Target::Region { x, y, w, h } => format!("region:{x},{y},{w},{h}"),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Encoder {
    /// HEVC 硬编（NVENC），近无损：qp 18。中间件首选。
    HevcNvenc { qp: u8 },
    H264Nvenc { qp: u8 },
    H264Amf { qp: u8 },
    /// AMD RDNA2 的 HEVC 硬编（RX 6750 GRE 等）。注意 RDNA2 不支持 AV1 编码。
    HevcAmf { qp: u8 },
    HevcQsv { qp: u8 },
    /// 软件回落，crf 14 ≈ 视觉无损。
    Libx265 { crf: u8 },
    Libx264 { crf: u8 },
}

impl Encoder {
    pub fn name(&self) -> &'static str {
        match self {
            Encoder::HevcNvenc { .. } => "hevc_nvenc",
            Encoder::H264Nvenc { .. } => "h264_nvenc",
            Encoder::H264Amf { .. } => "h264_amf",
            Encoder::HevcAmf { .. } => "hevc_amf",
            Encoder::HevcQsv { .. } => "hevc_qsv",
            Encoder::Libx265 { .. } => "libx265",
            Encoder::Libx264 { .. } => "libx264",
        }
    }

    /// 按名字构造。未知名字返回 None。
    pub fn from_name(name: &str, qp: u8) -> Option<Encoder> {
        Some(match name {
            "hevc_nvenc" => Encoder::HevcNvenc { qp },
            "h264_nvenc" => Encoder::H264Nvenc { qp },
            "h264_amf" => Encoder::H264Amf { qp },
            "hevc_amf" => Encoder::HevcAmf { qp },
            "hevc_qsv" => Encoder::HevcQsv { qp },
            "libx265" => Encoder::Libx265 { crf: qp.saturating_sub(4) },
            "libx264" => Encoder::Libx264 { crf: qp.saturating_sub(4) },
            _ => return None,
        })
    }

    fn args(&self) -> Vec<String> {
        let mut v: Vec<String> = Vec::new();
        let s = |v: &mut Vec<String>, a: &str| v.push(a.to_string());
        match *self {
            Encoder::HevcNvenc { qp } => {
                s(&mut v, "-c:v");
                s(&mut v, "hevc_nvenc");
                s(&mut v, "-preset");
                s(&mut v, "p5");
                s(&mut v, "-tune");
                s(&mut v, "ull");
                s(&mut v, "-rc");
                s(&mut v, "constqp");
                s(&mut v, "-qp");
                v.push(qp.to_string());
            }
            Encoder::H264Nvenc { qp } => {
                s(&mut v, "-c:v");
                s(&mut v, "h264_nvenc");
                s(&mut v, "-preset");
                s(&mut v, "p5");
                s(&mut v, "-tune");
                s(&mut v, "ull");
                s(&mut v, "-rc");
                s(&mut v, "constqp");
                s(&mut v, "-qp");
                v.push(qp.to_string());
            }
            Encoder::H264Amf { qp } | Encoder::HevcAmf { qp } => {
                s(&mut v, "-c:v");
                s(&mut v, self.name());
                s(&mut v, "-quality");
                s(&mut v, "speed");
                s(&mut v, "-rc");
                s(&mut v, "cqp");
                s(&mut v, "-qp_i");
                v.push(qp.to_string());
                s(&mut v, "-qp_p");
                v.push(qp.to_string());
            }
            Encoder::HevcQsv { qp } => {
                s(&mut v, "-c:v");
                s(&mut v, "hevc_qsv");
                s(&mut v, "-global_quality");
                v.push(qp.to_string());
            }
            Encoder::Libx265 { crf } => {
                s(&mut v, "-c:v");
                s(&mut v, "libx265");
                s(&mut v, "-preset");
                s(&mut v, "ultrafast");
                s(&mut v, "-crf");
                v.push(crf.to_string());
            }
            Encoder::Libx264 { crf } => {
                s(&mut v, "-c:v");
                s(&mut v, "libx264");
                s(&mut v, "-preset");
                s(&mut v, "ultrafast");
                s(&mut v, "-crf");
                v.push(crf.to_string());
            }
        }
        // 2 秒一个关键帧：时间轴 scrub 的寻道粒度
        s(&mut v, "-g");
        v.push("120".into());
        s(&mut v, "-pix_fmt");
        s(&mut v, "yuv420p");
        v
    }
}

#[derive(Clone, Debug)]
pub struct CaptureConfig {
    pub target: Target,
    pub fps: u32,
    /// None = 一直录到收到停止信号
    pub seconds: Option<f64>,
    pub encoder: Encoder,
    pub out: PathBuf,
    pub ffmpeg: PathBuf,
    /// 录屏时是否烧入系统光标。恒为 false —— 光标在渲染期自绘。
    pub draw_mouse: bool,
}

impl CaptureConfig {
    pub fn new(out: impl Into<PathBuf>) -> Self {
        Self {
            target: Target::Display { index: 0 },
            fps: 60,
            seconds: None,
            encoder: Encoder::HevcNvenc { qp: 18 },
            out: out.into(),
            ffmpeg: PathBuf::from("ffmpeg"),
            draw_mouse: false,
        }
    }
}

// ---------------------------------------------------------------------------
// 命令行构造（纯函数，可单测）
// ---------------------------------------------------------------------------

pub fn build_args(cfg: &CaptureConfig) -> Vec<String> {
    let mut a: Vec<String> = Vec::new();
    let push = |a: &mut Vec<String>, s: &str| a.push(s.to_string());

    push(&mut a, "-hide_banner");
    push(&mut a, "-y");
    push(&mut a, "-loglevel");
    push(&mut a, "warning");
    push(&mut a, "-nostats");
    // -progress 走 stdout 且不受 loglevel 抑制：用它拿"第一帧真正到达"的墙钟时刻，
    // 这才是视频 t=0 的锚点。进程启动到首帧实测相差约 900ms。
    push(&mut a, "-progress");
    push(&mut a, "pipe:1");
    push(&mut a, "-stats_period");
    push(&mut a, "0.1");

    match &cfg.target {
        Target::Display { index } => {
            push(&mut a, "-f");
            push(&mut a, "lavfi");
            push(&mut a, "-i");
            a.push(format!(
                "ddagrab=output_idx={index}:framerate={}:draw_mouse={}",
                cfg.fps,
                if cfg.draw_mouse { 1 } else { 0 }
            ));
            push(&mut a, "-vf");
            a.push(
                "hwdownload,format=bgra,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
                    .to_string(),
            );
        }
        Target::Window { title } => {
            push(&mut a, "-f");
            push(&mut a, "gdigrab");
            push(&mut a, "-framerate");
            a.push(cfg.fps.to_string());
            push(&mut a, "-draw_mouse");
            a.push(if cfg.draw_mouse { "1" } else { "0" }.to_string());
            push(&mut a, "-i");
            a.push(format!("title={title}"));
            push(&mut a, "-vf");
            a.push("scale=out_color_matrix=bt709:out_range=tv,format=yuv420p".to_string());
        }
        Target::Region { x, y, w, h } => {
            push(&mut a, "-f");
            push(&mut a, "gdigrab");
            push(&mut a, "-framerate");
            a.push(cfg.fps.to_string());
            push(&mut a, "-draw_mouse");
            a.push(if cfg.draw_mouse { "1" } else { "0" }.to_string());
            push(&mut a, "-offset_x");
            a.push(x.to_string());
            push(&mut a, "-offset_y");
            a.push(y.to_string());
            push(&mut a, "-video_size");
            a.push(format!("{w}x{h}"));
            push(&mut a, "-i");
            push(&mut a, "desktop");
            push(&mut a, "-vf");
            a.push("scale=out_color_matrix=bt709:out_range=tv,format=yuv420p".to_string());
        }
    }

    a.extend(cfg.encoder.args());

    // 保留真实帧间隔：ddagrab 静止时会跳过帧，passthrough 让时间戳如实反映
    push(&mut a, "-fps_mode");
    push(&mut a, "passthrough");
    push(&mut a, "-color_primaries");
    push(&mut a, "bt709");
    push(&mut a, "-color_trc");
    push(&mut a, "bt709");
    push(&mut a, "-colorspace");
    push(&mut a, "bt709");

    if let Some(secs) = cfg.seconds {
        push(&mut a, "-t");
        a.push(format!("{secs}"));
    }

    a.push(cfg.out.to_string_lossy().into_owned());
    a
}

// ---------------------------------------------------------------------------
// 子进程
// ---------------------------------------------------------------------------

pub struct CaptureProcess {
    child: Child,
    out: PathBuf,
    video_t0_us: Arc<AtomicI64>,
}

impl CaptureProcess {
    pub fn spawn(cfg: &CaptureConfig) -> io::Result<Self> {
        if let Some(dir) = cfg.out.parent() {
            fs::create_dir_all(dir)?;
        }
        let args = build_args(cfg);
        let mut child = Command::new(&cfg.ffmpeg)
            .args(&args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()?;

        // 后台读 -progress，抓首帧到达时刻作为视频 t=0 锚点
        let t0 = Arc::new(AtomicI64::new(-1));
        if let Some(stdout) = child.stdout.take() {
            let slot = Arc::clone(&t0);
            thread::spawn(move || {
                let reader = BufReader::new(stdout);
                for line in reader.lines().map_while(Result::ok) {
                    if slot.load(Ordering::Relaxed) >= 0 {
                        continue; // 继续排空，否则 ffmpeg 写管道阻塞
                    }
                    if let Some(rest) = line.strip_prefix("frame=") {
                        if rest.trim().parse::<u64>().map(|n| n >= 1).unwrap_or(false) {
                            slot.store(ssr_events::now_us(), Ordering::Relaxed);
                        }
                    }
                }
            });
        }

        Ok(Self {
            child,
            out: cfg.out.clone(),
            video_t0_us: t0,
        })
    }

    /// 视频 t=0 在事件时钟上的位置。返回 -1 表示还没抓到首帧。
    pub fn video_t0_us(&self) -> i64 {
        self.video_t0_us.load(Ordering::Relaxed)
    }

    pub fn pid(&self) -> u32 {
        self.child.id()
    }

    /// 优雅停止：向 ffmpeg stdin 写 `q`，它能正常收尾并写完文件尾。
    pub fn stop(&mut self) -> io::Result<()> {
        if let Some(mut stdin) = self.child.stdin.take() {
            let _ = stdin.write_all(b"q");
            let _ = stdin.flush();
            drop(stdin);
        }
        Ok(())
    }

    /// 立即终止（stop 超时后使用）。
    pub fn kill(&mut self) -> io::Result<()> {
        self.child.kill()
    }

    pub fn wait(&mut self) -> io::Result<std::process::ExitStatus> {
        self.child.wait()
    }

    pub fn try_wait(&mut self) -> io::Result<Option<std::process::ExitStatus>> {
        self.child.try_wait()
    }

    pub fn out_path(&self) -> &Path {
        &self.out
    }
}

// ---------------------------------------------------------------------------
// 帧索引
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct FrameIndex {
    pub pts_us: i64,
    pub dur_us: i64,
    pub keyframe: bool,
}

pub const IDX_MAGIC: u32 = 0x4658_4E44; // "FXND"
pub const IDX_REC: usize = 24;

pub fn write_index(path: &Path, frames: &[FrameIndex]) -> io::Result<()> {
    let mut buf: Vec<u8> = Vec::with_capacity(16 + frames.len() * IDX_REC);
    buf.extend_from_slice(&IDX_MAGIC.to_le_bytes()); // 0..4
    buf.extend_from_slice(&1u16.to_le_bytes()); // 4..6  version
    buf.extend_from_slice(&0u16.to_le_bytes()); // 6..8  padding —— 必须补，否则 count 错位 2 字节
    buf.extend_from_slice(&(frames.len() as u64).to_le_bytes()); // 8..16 count
    for f in frames {
        buf.extend_from_slice(&f.pts_us.to_le_bytes());
        buf.extend_from_slice(&f.dur_us.to_le_bytes());
        buf.extend_from_slice(&(if f.keyframe { 1u32 } else { 0u32 }).to_le_bytes());
        buf.extend_from_slice(&0u32.to_le_bytes());
    }
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir)?;
    }
    fs::write(path, buf)
}

pub fn read_index(path: &Path) -> io::Result<Vec<FrameIndex>> {
    let raw = fs::read(path)?;
    if raw.len() < 16 || u32::from_le_bytes(raw[0..4].try_into().unwrap()) != IDX_MAGIC {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "bad index magic"));
    }
    let n = u64::from_le_bytes(raw[8..16].try_into().unwrap()) as usize;
    let mut out = Vec::with_capacity(n);
    for i in 0..n {
        let o = 16 + i * IDX_REC;
        if o + IDX_REC > raw.len() {
            break;
        }
        out.push(FrameIndex {
            pts_us: i64::from_le_bytes(raw[o..o + 8].try_into().unwrap()),
            dur_us: i64::from_le_bytes(raw[o + 8..o + 16].try_into().unwrap()),
            keyframe: u32::from_le_bytes(raw[o + 16..o + 20].try_into().unwrap()) != 0,
        });
    }
    Ok(out)
}

/// 用 ffprobe 解析真实帧时间戳。VFR 下必须用 packet 级 pts，不能假设 CFR。
pub fn probe_frame_index(video: &Path, ffprobe: &Path) -> io::Result<Vec<FrameIndex>> {
    let out = Command::new(ffprobe)
        .args([
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time,duration_time,flags",
            "-of",
            "compact=p=0:nk=0",
        ])
        .arg(video)
        .output()?;
    if !out.status.success() {
        return Err(io::Error::new(
            io::ErrorKind::Other,
            format!(
                "ffprobe failed: {}",
                String::from_utf8_lossy(&out.stderr).trim()
            ),
        ));
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let mut frames: Vec<FrameIndex> = Vec::new();
    for line in text.lines() {
        let mut pts = None;
        let mut dur = 0f64;
        let mut key = false;
        for field in line.split('|') {
            let (k, v) = match field.split_once('=') {
                Some(kv) => kv,
                None => continue,
            };
            match k {
                "pts_time" => pts = v.parse::<f64>().ok(),
                "duration_time" => dur = v.parse::<f64>().unwrap_or(0.0),
                "flags" => key = v.contains('K'),
                _ => {}
            }
        }
        if let Some(p) = pts {
            frames.push(FrameIndex {
                pts_us: (p * 1_000_000.0).round() as i64,
                dur_us: (dur * 1_000_000.0).round() as i64,
                keyframe: key,
            });
        }
    }
    frames.sort_by_key(|f| f.pts_us);
    // 尾部补时长：最后一个包的 duration 常为 0，用中位帧间隔兜底
    if let Some(last) = frames.len().checked_sub(1) {
        if frames[last].dur_us <= 0 {
            let med = if frames.len() >= 2 {
                frames[frames.len() - 2].dur_us
            } else {
                0
            };
            frames[last].dur_us = if med > 0 { med } else { 16_667 };
        }
    }
    Ok(frames)
}

// ---------------------------------------------------------------------------
// 项目目录
// ---------------------------------------------------------------------------

/// 单个录制在 .ssproj 内的目录布局
pub struct RecordingDir {
    pub root: PathBuf,
    pub media: PathBuf,
}

impl RecordingDir {
    pub fn create(root: impl AsRef<Path>, id: &str) -> io::Result<Self> {
        let media = root.as_ref().join("media").join(id);
        fs::create_dir_all(&media)?;
        fs::create_dir_all(root.as_ref().join("thumbnails"))?;
        fs::create_dir_all(root.as_ref().join("cache").join("proxy"))?;
        Ok(Self {
            root: root.as_ref().to_path_buf(),
            media,
        })
    }

    pub fn video(&self) -> PathBuf {
        self.media.join("video.mkv")
    }

    pub fn index(&self) -> PathBuf {
        self.media.join("frames.idx")
    }

    pub fn events(&self) -> PathBuf {
        self.media.join("events.bin")
    }
}

/// 采集缺口记录（显示器休眠、目标销毁等），写入事件流。
pub fn record_gap(w: &mut EventWriter, t0_us: i64, t1_us: i64, reason: u32) -> io::Result<()> {
    w.push(ssr_events::Event::Gap {
        t0_us,
        t1_us,
        reason,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn display_args_contain_ddagrab_and_no_mouse() {
        let mut cfg = CaptureConfig::new("out.mkv");
        cfg.target = Target::Display { index: 0 };
        cfg.fps = 60;
        let a = build_args(&cfg);
        let joined = a.join(" ");
        assert!(joined.contains("ddagrab=output_idx=0:framerate=60:draw_mouse=0"));
        assert!(joined.contains("hwdownload"));
        assert!(joined.contains("hevc_nvenc"));
        assert!(joined.contains("-fps_mode passthrough"));
        assert!(a.last().unwrap().ends_with("out.mkv"));
    }

    #[test]
    fn seconds_bound_is_applied() {
        let mut cfg = CaptureConfig::new("out.mkv");
        cfg.seconds = Some(5.0);
        let a = build_args(&cfg);
        let i = a.iter().position(|s| s == "-t").expect("missing -t");
        assert_eq!(a[i + 1], "5");
    }

    #[test]
    fn index_roundtrip() {
        let frames = vec![
            FrameIndex {
                pts_us: 0,
                dur_us: 16_667,
                keyframe: true,
            },
            FrameIndex {
                pts_us: 16_667,
                dur_us: 16_667,
                keyframe: false,
            },
        ];
        let dir = std::env::temp_dir().join("ssr_idx_test");
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("a.idx");
        write_index(&p, &frames).unwrap();
        assert_eq!(read_index(&p).unwrap(), frames);
        let _ = std::fs::remove_file(&p);
    }
}
