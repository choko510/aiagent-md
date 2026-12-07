use serde::Serialize;
use std::time::Instant;

#[derive(Debug, Serialize)]
pub struct DesktopBenchReport {
    pub scenario: String,
    pub renderer: String,
    pub experimental_badge: String,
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
    pub scroll_anchor_preserved: bool,
    pub safe_start_source: String,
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
