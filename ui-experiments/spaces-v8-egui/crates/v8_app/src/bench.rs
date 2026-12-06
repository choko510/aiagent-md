use serde::Serialize;
use std::path::PathBuf;
use std::time::Instant;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BenchMode {
    None,
    Launch,
    Scroll10k,
    Stream50Hz,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RendererKind {
    Wgpu,
    Glow,
}

impl RendererKind {
    pub fn as_str(self) -> &'static str {
        match self {
            RendererKind::Wgpu => "wgpu",
            RendererKind::Glow => "glow",
        }
    }
}

#[derive(Debug, Clone)]
pub struct CliConfig {
    pub fixture_count: Option<usize>,
    pub bench_mode: BenchMode,
    pub bench_out: Option<PathBuf>,
    pub idle_hold_secs: Option<f64>,
    pub renderer: RendererKind,
    pub start_stream: bool,
}

impl Default for CliConfig {
    fn default() -> Self {
        Self {
            fixture_count: None,
            bench_mode: BenchMode::None,
            bench_out: None,
            idle_hold_secs: None,
            renderer: RendererKind::Wgpu,
            start_stream: false,
        }
    }
}

impl CliConfig {
    pub fn parse_args() -> Self {
        let mut cfg = Self::default();
        let mut args = std::env::args().skip(1);
        while let Some(arg) = args.next() {
            match arg.as_str() {
                "--fixture" => {
                    if let Some(val) = args.next() {
                        cfg.fixture_count = match val.as_str() {
                            "10k" | "10000" => Some(10_000),
                            "100" => Some(100),
                            other => other.parse::<usize>().ok(),
                        };
                    }
                }
                "--renderer" => {
                    if let Some(val) = args.next() {
                        cfg.renderer = match val.as_str() {
                            "glow" => RendererKind::Glow,
                            _ => RendererKind::Wgpu,
                        };
                    }
                }
                "--bench-launch" => {
                    cfg.bench_mode = BenchMode::Launch;
                    cfg.bench_out = args.next().map(PathBuf::from);
                }
                "--bench-scroll" => {
                    cfg.bench_mode = BenchMode::Scroll10k;
                    cfg.bench_out = args.next().map(PathBuf::from);
                    if cfg.fixture_count.is_none() {
                        cfg.fixture_count = Some(10_000);
                    }
                }
                "--bench-stream" => {
                    cfg.bench_mode = BenchMode::Stream50Hz;
                    cfg.bench_out = args.next().map(PathBuf::from);
                    cfg.start_stream = true;
                    if cfg.fixture_count.is_none() {
                        cfg.fixture_count = Some(100);
                    }
                }
                "--idle-hold-secs" => {
                    if let Some(val) = args.next() {
                        cfg.idle_hold_secs = val.parse::<f64>().ok();
                    }
                }
                "--stream" => {
                    cfg.start_stream = true;
                }
                _ => {}
            }
        }
        cfg
    }
}

#[derive(Debug, Serialize)]
pub struct BenchReport {
    pub scenario: String,
    pub renderer: String,
    pub fixture_count: usize,
    pub first_interactive_ms: f64,
    pub frame_count: usize,
    pub update_cpu_mean_ms: f64,
    pub update_cpu_p95_ms: f64,
    pub update_cpu_max_ms: f64,
    pub frame_interval_mean_ms: f64,
    pub frame_interval_p95_ms: f64,
    pub frame_interval_max_ms: f64,
    pub max_visible_items: usize,
    pub min_visible_items: usize,
    pub total_virtual_height: f32,
    pub queue_max_observed: usize,
    pub queue_total_pushed: u64,
    pub queue_total_coalesced: u64,
    pub queue_total_evicted: u64,
    pub scroll_anchor_preserved: bool,
    pub proportional_jp_font: Option<String>,
    pub monospace_font: Option<String>,
    pub update_cpu_samples_ms: Vec<f64>,
    pub frame_interval_samples_ms: Vec<f64>,
}

pub struct BenchTracker {
    pub process_start: Instant,
    pub first_frame_ms: Option<f64>,
    pub update_cpu_ms: Vec<f64>,
    pub frame_intervals_ms: Vec<f64>,
    pub last_frame_start: Option<Instant>,
    pub visible_counts: Vec<usize>,
    pub scroll_step: usize,
    pub bench_started_at: Option<Instant>,
    pub finished: bool,
    pub scroll_anchor_ok: bool,
}

impl BenchTracker {
    pub fn new(process_start: Instant) -> Self {
        Self {
            process_start,
            first_frame_ms: None,
            update_cpu_ms: Vec::new(),
            frame_intervals_ms: Vec::new(),
            last_frame_start: None,
            visible_counts: Vec::new(),
            scroll_step: 0,
            bench_started_at: None,
            finished: false,
            scroll_anchor_ok: true,
        }
    }
}

pub fn percentile_95(samples: &[f64]) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    let mut sorted = samples.to_vec();
    sorted.sort_by(|a, b| a.total_cmp(b));
    let idx = ((sorted.len() as f64) * 0.95).ceil() as usize;
    let clamped = idx.saturating_sub(1).min(sorted.len() - 1);
    sorted[clamped]
}

pub fn mean(samples: &[f64]) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    samples.iter().sum::<f64>() / (samples.len() as f64)
}

pub fn max_val(samples: &[f64]) -> f64 {
    samples.iter().copied().fold(0.0_f64, f64::max)
}
