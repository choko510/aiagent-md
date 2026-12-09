use serde::Serialize;
use std::time::Instant;

/// Fixed-capacity O(1)-memory ring buffer for optional normal-mode frame telemetry.
/// Never allocates on the heap after creation.
#[derive(Debug, Clone)]
pub struct ProductFrameTelemetry<const N: usize = 128> {
    samples: [f64; N],
    head: usize,
    len: usize,
}

impl<const N: usize> Default for ProductFrameTelemetry<N> {
    fn default() -> Self {
        Self::new()
    }
}

impl<const N: usize> ProductFrameTelemetry<N> {
    #[must_use]
    pub const fn new() -> Self {
        Self {
            samples: [0.0; N],
            head: 0,
            len: 0,
        }
    }

    pub fn record(&mut self, value_ms: f64) {
        if N == 0 {
            return;
        }
        self.samples[self.head] = value_ms;
        self.head = (self.head + 1) % N;
        if self.len < N {
            self.len += 1;
        }
    }

    #[must_use]
    pub const fn len(&self) -> usize {
        self.len
    }

    #[must_use]
    pub const fn is_empty(&self) -> bool {
        self.len == 0
    }

    #[must_use]
    pub const fn capacity(&self) -> usize {
        N
    }

    #[must_use]
    pub fn p95_ms(&self) -> f64 {
        percentile_95(&self.samples[..self.len])
    }
}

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

    /// Marks the benchmark complete so no trailing frames can append further samples.
    pub fn stop(&mut self) {
        self.finished = true;
    }

    /// Records the start of a benchmark frame if the benchmark is still active.
    pub fn record_frame_start(&mut self, frame_start: Instant) {
        if self.finished {
            return;
        }
        if let Some(prev) = self.last_frame_start {
            let interval_ms = frame_start.duration_since(prev).as_secs_f64() * 1000.0;
            self.frame_intervals_ms.push(interval_ms);
        }
        self.last_frame_start = Some(frame_start);
    }

    /// Records frame completion metrics if the benchmark is still active.
    pub fn record_frame_end(&mut self, update_ms: f64, visible_count: usize) {
        if self.finished {
            return;
        }
        self.update_cpu_ms.push(update_ms);
        self.visible_counts.push(visible_count);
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bench_tracker_stops_accumulating_after_stop() {
        let start = Instant::now();
        let mut tracker = BenchTracker::new(start);
        tracker.record_frame_start(start);
        tracker.record_frame_end(1.5, 10);
        tracker.stop();
        tracker.record_frame_start(Instant::now());
        tracker.record_frame_end(2.5, 20);
        assert_eq!(tracker.update_cpu_ms.len(), 1);
        assert_eq!(tracker.visible_counts.len(), 1);
        assert!(tracker.frame_intervals_ms.is_empty());
    }

    #[test]
    fn product_frame_telemetry_stays_bounded_in_o1_memory() {
        let mut ring: ProductFrameTelemetry<128> = ProductFrameTelemetry::new();
        for i in 0..10_000 {
            ring.record((i % 16) as f64);
        }
        assert_eq!(ring.len(), 128);
        assert_eq!(ring.capacity(), 128);
        assert!(ring.p95_ms() >= 14.0);
    }
}
