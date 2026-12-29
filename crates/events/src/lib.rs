//! ssr-events —— 光标与输入事件采集，以及可 mmap 的定长二进制事件流。
//!
//! 设计约束：
//! 1. **零外部依赖**（本机无 registry 缓存），全部 hand-rolled FFI。
//! 2. 记录定长 32 字节，可按时间二分查找随机访问，供渲染期查询任意 t 的光标位置。
//! 3. 时间基准为 QueryPerformanceCounter 单调时钟，单位微秒；禁止 wall clock。
//! 4. 只记录光标与按键状态，**不记录键盘内容**。

use std::fs::File;
use std::io::{self, BufWriter, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

// ---------------------------------------------------------------------------
// 平台层
// ---------------------------------------------------------------------------

#[cfg(windows)]
mod sys {
    #![allow(non_snake_case, dead_code)]

    #[repr(C)]
    #[derive(Clone, Copy, Default, Debug)]
    pub struct POINT {
        pub x: i32,
        pub y: i32,
    }

    #[repr(C)]
    #[derive(Clone, Copy, Default, Debug)]
    pub struct CURSORINFO {
        pub cbSize: u32,
        pub flags: u32,
        pub hCursor: isize,
        pub ptScreenPos: POINT,
    }

    pub const CURSOR_SHOWING: u32 = 0x0000_0001;
    pub const SM_XVIRTUALSCREEN: i32 = 76;
    pub const SM_YVIRTUALSCREEN: i32 = 77;
    pub const SM_CXVIRTUALSCREEN: i32 = 78;
    pub const SM_CYVIRTUALSCREEN: i32 = 79;
    /// -4 == DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2，Win10 1703+ 可用。
    pub const DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2: isize = -4;

    #[link(name = "user32")]
    extern "system" {
        pub fn GetCursorPos(lpPoint: *mut POINT) -> i32;
        pub fn GetCursorInfo(pci: *mut CURSORINFO) -> i32;
        pub fn GetAsyncKeyState(vKey: i32) -> i16;
        pub fn GetSystemMetrics(nIndex: i32) -> i32;
        pub fn SetProcessDpiAwarenessContext(value: isize) -> i32;
    }

    #[link(name = "kernel32")]
    extern "system" {
        pub fn QueryPerformanceCounter(lpPerformanceCount: *mut i64) -> i32;
        pub fn QueryPerformanceFrequency(lpFrequency: *mut i64) -> i32;
    }
}

#[cfg(not(windows))]
mod sys {
    //! 非 Windows 占位实现，保证 workspace 可在任意平台 cargo check。
    #[derive(Clone, Copy, Default, Debug)]
    pub struct POINT {
        pub x: i32,
        pub y: i32,
    }
    #[derive(Clone, Copy, Default, Debug)]
    pub struct CURSORINFO {
        pub cbSize: u32,
        pub flags: u32,
        pub hCursor: isize,
        pub ptScreenPos: POINT,
    }
    pub const CURSOR_SHOWING: u32 = 1;
    pub const SM_XVIRTUALSCREEN: i32 = 76;
    pub const SM_YVIRTUALSCREEN: i32 = 77;
    pub const SM_CXVIRTUALSCREEN: i32 = 78;
    pub const SM_CYVIRTUALSCREEN: i32 = 79;
    pub const DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2: isize = -4;

    pub unsafe fn GetCursorPos(_p: *mut POINT) -> i32 {
        0
    }
    pub unsafe fn GetCursorInfo(_p: *mut CURSORINFO) -> i32 {
        0
    }
    pub unsafe fn GetAsyncKeyState(_v: i32) -> i16 {
        0
    }
    pub unsafe fn GetSystemMetrics(_i: i32) -> i32 {
        0
    }
    pub unsafe fn SetProcessDpiAwarenessContext(_v: isize) -> i32 {
        0
    }
    pub unsafe fn QueryPerformanceFrequency(lp: *mut i64) -> i32 {
        *lp = 10_000_000;
        1
    }
    pub unsafe fn QueryPerformanceCounter(lp: *mut i64) -> i32 {
        *lp = 0;
        1
    }
}

// ---------------------------------------------------------------------------
// 时钟
// ---------------------------------------------------------------------------

static QPC_FREQ: OnceLock<i64> = OnceLock::new();

fn qpc_freq() -> i64 {
    *QPC_FREQ.get_or_init(|| {
        let mut f = 0i64;
        unsafe {
            sys::QueryPerformanceFrequency(&mut f);
        }
        if f <= 0 {
            10_000_000
        } else {
            f
        }
    })
}

/// 单调时钟，微秒。所有时间戳必须来自这里，避免 NTP 跳变造成时间轴断层。
pub fn now_us() -> i64 {
    let mut c = 0i64;
    unsafe {
        sys::QueryPerformanceCounter(&mut c);
    }
    ((c as i128) * 1_000_000 / (qpc_freq() as i128)) as i64
}

/// 必须在任何坐标采集之前调用，否则多显示器 + 缩放下拿到的是逻辑像素。
pub fn enable_per_monitor_dpi_awareness() {
    unsafe {
        sys::SetProcessDpiAwarenessContext(sys::DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}

/// 虚拟桌面边界 (x, y, w, h)，物理像素。多显示器时 x/y 可能为负。
pub fn virtual_screen() -> (i32, i32, i32, i32) {
    unsafe {
        (
            sys::GetSystemMetrics(sys::SM_XVIRTUALSCREEN),
            sys::GetSystemMetrics(sys::SM_YVIRTUALSCREEN),
            sys::GetSystemMetrics(sys::SM_CXVIRTUALSCREEN),
            sys::GetSystemMetrics(sys::SM_CYVIRTUALSCREEN),
        )
    }
}

// ---------------------------------------------------------------------------
// 采样
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Sample {
    pub t_us: i64,
    pub x: i32,
    pub y: i32,
    /// 系统光标句柄，渲染期据此选择自绘光标样式（箭头/IBeam/手型）。
    pub cursor_handle: u32,
    pub visible: bool,
}

pub fn sample_cursor() -> Sample {
    let mut ci = sys::CURSORINFO {
        cbSize: std::mem::size_of::<sys::CURSORINFO>() as u32,
        ..Default::default()
    };
    let ok = unsafe { sys::GetCursorInfo(&mut ci) } != 0;
    Sample {
        t_us: now_us(),
        x: ci.ptScreenPos.x,
        y: ci.ptScreenPos.y,
        cursor_handle: ci.hCursor as u32,
        visible: ok && (ci.flags & sys::CURSOR_SHOWING) != 0,
    }
}

/// 采样线程句柄；drop 即停。
pub struct SamplerHandle {
    stop: Arc<AtomicBool>,
    join: Option<JoinHandle<()>>,
}

impl SamplerHandle {
    pub fn stop(mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(j) = self.join.take() {
            let _ = j.join();
        }
    }
}

impl Drop for SamplerHandle {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(j) = self.join.take() {
            let _ = j.join();
        }
    }
}

/// 以 `hz` 频率采样光标。125Hz 足够覆盖 60fps 输出的时间重映射。
pub fn spawn_sampler<F>(hz: u32, mut on_sample: F) -> SamplerHandle
where
    F: FnMut(Sample) + Send + 'static,
{
    let stop = Arc::new(AtomicBool::new(false));
    let flag = Arc::clone(&stop);
    let period = Duration::from_micros((1_000_000u64 / hz.max(1) as u64).max(1));
    let join = thread::spawn(move || {
        let mut next = Instant::now();
        while !flag.load(Ordering::Relaxed) {
            on_sample(sample_cursor());
            next += period;
            let now = Instant::now();
            if next > now {
                thread::sleep(next - now);
            } else {
                // 落后超过一个周期就重新对齐，避免累积漂移到采样爆炸
                next = now;
            }
        }
    });
    SamplerHandle {
        stop,
        join: Some(join),
    }
}

// ---------------------------------------------------------------------------
// 按键边沿
// ---------------------------------------------------------------------------

/// 虚拟键码：1=左键 2=右键 3=中键 4=X1 5=X2
const BUTTON_VKS: [(u8, i32); 5] = [(1, 0x01), (2, 0x02), (3, 0x04), (4, 0x05), (5, 0x06)];

#[derive(Default)]
pub struct ButtonTracker {
    prev: [bool; 5],
}

impl ButtonTracker {
    pub fn new() -> Self {
        Self::default()
    }

    /// 返回本次轮询检测到的状态变化 (button_id, is_down)。
    pub fn poll(&mut self) -> Vec<(u8, bool)> {
        let mut out = Vec::new();
        for (i, (id, vk)) in BUTTON_VKS.iter().enumerate() {
            let down = (unsafe { sys::GetAsyncKeyState(*vk) } as u16 & 0x8000) != 0;
            if down != self.prev[i] {
                self.prev[i] = down;
                out.push((*id, down));
            }
        }
        out
    }
}

// ---------------------------------------------------------------------------
// 事件流格式
// ---------------------------------------------------------------------------

pub const MAGIC: u32 = 0x5353_5201; // "SSR" + version nibble
pub const VERSION: u16 = 1;
pub const HEADER_SIZE: usize = 32;
pub const REC_SIZE: usize = 32;

pub const KIND_CURSOR: u8 = 1;
pub const KIND_BUTTON: u8 = 2;
pub const KIND_GAP: u8 = 3;

pub const FLAG_VISIBLE: u8 = 0b0000_0001;

#[derive(Clone, Copy, Debug)]
pub enum Event {
    Cursor(Sample),
    Button {
        t_us: i64,
        button: u8,
        down: bool,
        x: i32,
        y: i32,
    },
    /// 采集缺口（显示器休眠 / 目标窗口销毁 / 权限撤销）。
    Gap {
        t0_us: i64,
        t1_us: i64,
        reason: u32,
    },
}

impl Event {
    pub fn t_us(&self) -> i64 {
        match self {
            Event::Cursor(s) => s.t_us,
            Event::Button { t_us, .. } => *t_us,
            Event::Gap { t0_us, .. } => *t0_us,
        }
    }

    fn encode(&self) -> [u8; REC_SIZE] {
        let mut buf = [0u8; REC_SIZE];
        let (t, kind) = match self {
            Event::Cursor(_) => (self.t_us(), KIND_CURSOR),
            Event::Button { .. } => (self.t_us(), KIND_BUTTON),
            Event::Gap { .. } => (self.t_us(), KIND_GAP),
        };
        buf[0..8].copy_from_slice(&t.to_le_bytes());
        buf[8] = kind;
        let (a, b, c, d): (i32, i32, i32, i32) = match self {
            Event::Cursor(s) => (
                s.x,
                s.y,
                s.cursor_handle as i32,
                if s.visible { FLAG_VISIBLE as i32 } else { 0 },
            ),
            Event::Button {
                button, down, x, y, ..
            } => (*button as i32, *down as i32, *x, *y),
            // 缺口存相对时长（i32 微秒≈35 分钟，够用），避免高低位拼接的复杂度
            Event::Gap { t1_us, reason, .. } => (*reason as i32, (*t1_us - t) as i32, 0, 0),
        };
        buf[12..16].copy_from_slice(&a.to_le_bytes());
        buf[16..20].copy_from_slice(&b.to_le_bytes());
        buf[20..24].copy_from_slice(&c.to_le_bytes());
        buf[24..28].copy_from_slice(&d.to_le_bytes());
        buf
    }

    pub fn decode(rec: &[u8; REC_SIZE]) -> io::Result<Event> {
        let t = i64::from_le_bytes(rec[0..8].try_into().unwrap());
        let i32_at = |o: usize| i32::from_le_bytes(rec[o..o + 4].try_into().unwrap());
        let (a, b, c, d) = (i32_at(12), i32_at(16), i32_at(20), i32_at(24));
        Ok(match rec[8] {
            KIND_CURSOR => Event::Cursor(Sample {
                t_us: t,
                x: a,
                y: b,
                cursor_handle: c as u32,
                visible: d & FLAG_VISIBLE as i32 != 0,
            }),
            KIND_BUTTON => Event::Button {
                t_us: t,
                button: a as u8,
                down: b != 0,
                x: c,
                y: d,
            },
            KIND_GAP => Event::Gap {
                t0_us: t,
                t1_us: t + b as i64,
                reason: a as u32,
            },
            other => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("unknown event kind {other}"),
                ))
            }
        })
    }
}

// ---------------------------------------------------------------------------
// 写入
// ---------------------------------------------------------------------------

pub struct EventWriter {
    file: BufWriter<File>,
    path: PathBuf,
    t0_us: i64,
    count: u64,
}

impl EventWriter {
    pub fn create(path: impl AsRef<Path>, screen: (i32, i32, u32, u32)) -> io::Result<Self> {
        let path = path.as_ref().to_path_buf();
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let f = File::create(&path)?;
        let mut w = BufWriter::with_capacity(1 << 20, f);
        let mut header = [0u8; HEADER_SIZE];
        header[0..4].copy_from_slice(&MAGIC.to_le_bytes());
        header[4..6].copy_from_slice(&VERSION.to_le_bytes());
        header[8..16].copy_from_slice(&now_us().to_le_bytes());
        header[16..20].copy_from_slice(&(screen.0 as i32).to_le_bytes());
        header[20..24].copy_from_slice(&(screen.1 as i32).to_le_bytes());
        header[24..28].copy_from_slice(&screen.2.to_le_bytes());
        header[28..32].copy_from_slice(&screen.3.to_le_bytes());
        w.write_all(&header)?;
        Ok(Self {
            file: w,
            path,
            t0_us: now_us(),
            count: 0,
        })
    }

    pub fn push(&mut self, ev: Event) -> io::Result<()> {
        self.file.write_all(&ev.encode())?;
        self.count += 1;
        Ok(())
    }

    pub fn count(&self) -> u64 {
        self.count
    }

    pub fn t0_us(&self) -> i64 {
        self.t0_us
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn flush(&mut self) -> io::Result<()> {
        self.file.flush()
    }
}

// ---------------------------------------------------------------------------
// 读取（供 autozoom 与测试使用）
// ---------------------------------------------------------------------------

pub struct EventReader {
    file: File,
    len_records: u64,
}

impl EventReader {
    pub fn open(path: impl AsRef<Path>) -> io::Result<Self> {
        let mut file = File::open(path)?;
        let mut header = [0u8; HEADER_SIZE];
        file.read_exact(&mut header)?;
        if u32::from_le_bytes(header[0..4].try_into().unwrap()) != MAGIC {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "bad magic"));
        }
        let total = file.metadata()?.len() as usize;
        let len_records = ((total - HEADER_SIZE) / REC_SIZE) as u64;
        Ok(Self { file, len_records })
    }

    pub fn len(&self) -> u64 {
        self.len_records
    }

    pub fn is_empty(&self) -> bool {
        self.len_records == 0
    }

    /// 读取全部事件（10 分钟录制约 7.5 万条，内存可接受）。
    pub fn read_all(&mut self) -> io::Result<Vec<Event>> {
        self.file.seek(SeekFrom::Start(HEADER_SIZE as u64))?;
        let mut raw = Vec::with_capacity(self.len_records as usize * REC_SIZE);
        self.file.read_to_end(&mut raw)?;
        let mut out = Vec::with_capacity(self.len_records as usize);
        for chunk in raw.chunks_exact(REC_SIZE) {
            out.push(Event::decode(chunk.try_into().unwrap())?);
        }
        Ok(out)
    }
}

/// 在时间轴上二分查找：返回 t_us 时刻的光标位置（线性插值），用于渲染期查询。
pub fn cursor_at(samples: &[Sample], t_us: i64) -> Option<(f32, f32)> {
    if samples.is_empty() {
        return None;
    }
    let mut lo = 0usize;
    let mut hi = samples.len();
    while lo < hi {
        let mid = (lo + hi) / 2;
        if samples[mid].t_us < t_us {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    match (lo.checked_sub(1), samples.get(lo)) {
        (Some(i), Some(j)) if j.t_us > samples[i].t_us => {
            let span = (j.t_us - samples[i].t_us) as f32;
            let k = ((t_us - samples[i].t_us) as f32 / span).clamp(0.0, 1.0);
            Some((
                samples[i].x as f32 + (j.x - samples[i].x) as f32 * k,
                samples[i].y as f32 + (j.y - samples[i].y) as f32 * k,
            ))
        }
        (Some(i), _) => Some((samples[i].x as f32, samples[i].y as f32)),
        (None, Some(j)) => Some((j.x as f32, j.y as f32)),
        (None, None) => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encode_decode_roundtrip() {
        let evs = [
            Event::Cursor(Sample {
                t_us: 123,
                x: -5,
                y: 900,
                cursor_handle: 42,
                visible: true,
            }),
            Event::Button {
                t_us: 456,
                button: 1,
                down: true,
                x: 10,
                y: 20,
            },
            Event::Gap {
                t0_us: 100,
                t1_us: 200,
                reason: 7,
            },
        ];
        for ev in evs {
            let bytes = ev.encode();
            let back = Event::decode(&bytes).unwrap();
            assert_eq!(back.t_us(), ev.t_us());
        }
    }

    #[test]
    fn cursor_interpolation() {
        let s = vec![
            Sample {
                t_us: 0,
                x: 0,
                y: 0,
                cursor_handle: 0,
                visible: true,
            },
            Sample {
                t_us: 1000,
                x: 100,
                y: 200,
                cursor_handle: 0,
                visible: true,
            },
        ];
        let (x, y) = cursor_at(&s, 500).unwrap();
        assert!((x - 50.0).abs() < 0.01 && (y - 100.0).abs() < 0.01);
        assert_eq!(cursor_at(&s, 5000), Some((100.0, 200.0)));
    }
}
