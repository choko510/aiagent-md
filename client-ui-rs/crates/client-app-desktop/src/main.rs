use client_app_desktop::bench::{BenchTracker, DesktopBenchReport, max_val, mean, percentile_95};
use client_app_desktop::cli::{BenchMode, CliConfig, EXPERIMENTAL_BADGE_TEXT};
use client_app_desktop::fonts::install_system_fonts;
use client_app_desktop::state::DesktopAppState;
use eframe::egui;
use std::time::{Duration, Instant};

struct ExperimentalDesktopApp {
    state: DesktopAppState,
    cli: CliConfig,
    tracker: BenchTracker,
}

impl ExperimentalDesktopApp {
    fn new(cc: &eframe::CreationContext<'_>, cli: CliConfig, process_start: Instant) -> Self {
        let font_info = install_system_fonts(&cc.egui_ctx);
        let state = DesktopAppState::new(&cli, &cc.egui_ctx, font_info);

        if let Some(hold_secs) = cli.idle_hold_secs {
            let ctx_close = cc.egui_ctx.clone();
            std::thread::spawn(move || {
                std::thread::sleep(Duration::from_secs_f64(hold_secs));
                ctx_close.send_viewport_cmd(egui::ViewportCommand::Close);
                ctx_close.request_repaint();
            });
        }

        Self {
            state,
            cli,
            tracker: BenchTracker::new(process_start),
        }
    }

    fn write_bench_report(&mut self, scenario: &str) {
        let Some(out_path) = &self.cli.bench_out else {
            return;
        };
        let report = DesktopBenchReport {
            scenario: scenario.to_string(),
            renderer: "glow".to_string(),
            experimental_badge: EXPERIMENTAL_BADGE_TEXT.to_string(),
            fixture_count: self.state.messages.len(),
            first_interactive_ms: self.tracker.first_frame_ms.unwrap_or(0.0),
            frame_count: self.tracker.update_cpu_ms.len(),
            update_cpu_mean_ms: mean(&self.tracker.update_cpu_ms),
            update_cpu_p95_ms: percentile_95(&self.tracker.update_cpu_ms),
            update_cpu_max_ms: max_val(&self.tracker.update_cpu_ms),
            frame_interval_mean_ms: mean(&self.tracker.frame_intervals_ms),
            frame_interval_p95_ms: percentile_95(&self.tracker.frame_intervals_ms),
            frame_interval_max_ms: max_val(&self.tracker.frame_intervals_ms),
            max_visible_items: self
                .tracker
                .visible_counts
                .iter()
                .copied()
                .max()
                .unwrap_or(0),
            min_visible_items: self
                .tracker
                .visible_counts
                .iter()
                .copied()
                .min()
                .unwrap_or(0),
            total_virtual_height: self.state.virtualizer.total_height(),
            scroll_anchor_preserved: self.tracker.scroll_anchor_ok,
            safe_start_source: self.state.safe_start_source_label().to_string(),
            proportional_jp_font: self.state.font_info.proportional_jp.clone(),
            monospace_font: self.state.font_info.monospace_font.clone(),
            update_cpu_samples_ms: self.tracker.update_cpu_ms.clone(),
            frame_interval_samples_ms: self.tracker.frame_intervals_ms.clone(),
        };
        if let Some(parent) = out_path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        if let Ok(json) = serde_json::to_string_pretty(&report) {
            let _ = std::fs::write(out_path, json);
        }
    }
}

impl eframe::App for ExperimentalDesktopApp {
    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        let ctx = ui.ctx().clone();
        let frame_start = Instant::now();
        if let Some(prev) = self.tracker.last_frame_start {
            let interval_ms = frame_start.duration_since(prev).as_secs_f64() * 1000.0;
            self.tracker.frame_intervals_ms.push(interval_ms);
        }
        self.tracker.last_frame_start = Some(frame_start);

        if self.cli.bench_mode == BenchMode::Scroll10k && !self.tracker.finished {
            let total_h = self.state.virtualizer.total_height();
            let step = self.tracker.scroll_step;
            let max_steps = 150usize;
            if step < max_steps {
                let t_norm = if step < max_steps / 2 {
                    step as f32 / (max_steps as f32 / 2.0)
                } else {
                    1.0 - ((step - max_steps / 2) as f32 / (max_steps as f32 / 2.0))
                };
                let max_scroll = (total_h - self.state.last_viewport_h).max(1.0);
                self.state.program_scroll_y = Some(max_scroll * t_norm);
                self.tracker.scroll_step += 1;
                ctx.request_repaint();
            } else {
                let mid_y = (total_h * 0.4).max(100.0);
                let anchor = self
                    .state
                    .virtualizer
                    .capture_anchor(mid_y, self.state.last_viewport_h);
                if let Some(last) = self.state.messages.last_mut() {
                    last.content
                        .push_str("\nAnchor test extra lines\nLine 2\nLine 3");
                }
                self.state
                    .virtualizer
                    .sync_messages(&self.state.messages, self.state.last_content_w);
                let restored = self
                    .state
                    .virtualizer
                    .resolve_anchor(&anchor, self.state.last_viewport_h);
                self.tracker.scroll_anchor_ok = (restored - mid_y).abs() < 2.0;

                self.tracker.finished = true;
                self.write_bench_report("p03_scroll_10k");
                ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            }
        }

        let tel = self.state.render_ui(ui);
        let update_ms = frame_start.elapsed().as_secs_f64() * 1000.0;
        self.tracker.update_cpu_ms.push(update_ms);
        self.tracker.visible_counts.push(tel.visible_message_count);

        if self.tracker.first_frame_ms.is_none() {
            let first_ms = self.tracker.process_start.elapsed().as_secs_f64() * 1000.0;
            self.tracker.first_frame_ms = Some(first_ms);
            self.state.mark_first_frame_succeeded();
            println!("FIRST_FRAME_MS={first_ms:.3}");
            if matches!(
                self.cli.bench_mode,
                BenchMode::Launch | BenchMode::SmokeBench
            ) && !self.tracker.finished
            {
                self.tracker.finished = true;
                let scenario = if self.cli.bench_mode == BenchMode::SmokeBench {
                    "smoke_bench"
                } else {
                    "p02_launch"
                };
                self.write_bench_report(scenario);
                ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            }
        }

        if let Some(hold_secs) = self.cli.idle_hold_secs
            && self.tracker.process_start.elapsed().as_secs_f64() >= hold_secs
        {
            ctx.send_viewport_cmd(egui::ViewportCommand::Close);
        }
    }
}

fn main() -> eframe::Result<()> {
    let process_start = Instant::now();
    let cli = CliConfig::parse_args();

    // Strictly Glow only (wgpu excluded per Wave 0 Windows benchmark failure).
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("aiagent-md / Spaces V8 — EXPERIMENTAL (Windows Native Preview)")
            .with_inner_size([1360.0, 860.0])
            .with_min_inner_size([720.0, 520.0]),
        renderer: eframe::Renderer::Glow,
        ..Default::default()
    };

    let cli_for_app = cli.clone();
    eframe::run_native(
        "aiagent-spaces-v8-desktop-experimental",
        options,
        Box::new(move |cc| {
            Ok(Box::new(ExperimentalDesktopApp::new(
                cc,
                cli_for_app,
                process_start,
            )))
        }),
    )
}
