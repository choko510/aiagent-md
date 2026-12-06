mod bench;
mod fonts;
mod theme;
mod ui;

use bench::{BenchMode, BenchReport, BenchTracker, CliConfig, RendererKind, max_val, mean, percentile_95};
use eframe::egui;
use fonts::{LoadedFontInfo, install_system_fonts};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};
use std::time::{Duration, Instant};
use theme::{apply_v8_visuals, tokens_for};
use ui::{
    UiOverlays, load_fixture_into_active, render_channel_column, render_dialogs,
    render_home_flyout, render_main_area, render_rail, render_right_panel, render_toast,
};
use v8_core::flyout::HomeFlyoutMachine;
use v8_core::model::{AppState, AuthorRole, simple_msg};
use v8_core::stream_queue::{CoalescedStreamQueue, StreamDelta};
use v8_core::virtualizer::MessageVirtualizer;

struct SpacesV8App {
    state: AppState,
    virt: MessageVirtualizer,
    flyout: HomeFlyoutMachine,
    overlays: UiOverlays,
    font_info: LoadedFontInfo,
    stream_queue: Arc<Mutex<CoalescedStreamQueue>>,
    stream_active: Arc<AtomicBool>,
    stream_handle: Option<std::thread::JoinHandle<()>>,
    stream_msg_id: String,
    cli: CliConfig,
    tracker: BenchTracker,
}

impl SpacesV8App {
    fn new(cc: &eframe::CreationContext<'_>, cli: CliConfig, process_start: Instant) -> Self {
        let font_info = install_system_fonts(&cc.egui_ctx);
        let mut state = AppState::seed();
        apply_v8_visuals(&cc.egui_ctx, state.light);

        let mut virt = MessageVirtualizer::new(8.0);
        if let Some(count) = cli.fixture_count {
            load_fixture_into_active(&mut state, &mut virt, count);
        }

        let stream_queue = Arc::new(Mutex::new(CoalescedStreamQueue::default()));
        let stream_active = Arc::new(AtomicBool::new(false));
        let mut app = Self {
            state,
            virt,
            flyout: HomeFlyoutMachine::new(),
            overlays: UiOverlays::default(),
            font_info,
            stream_queue,
            stream_active,
            stream_handle: None,
            stream_msg_id: "stream-live-0".into(),
            cli: cli.clone(),
            tracker: BenchTracker::new(process_start),
        };

        if cli.start_stream {
            app.start_stream(&cc.egui_ctx);
        }
        if let Some(hold_secs) = cli.idle_hold_secs {
            let ctx_close = cc.egui_ctx.clone();
            std::thread::spawn(move || {
                std::thread::sleep(Duration::from_secs_f64(hold_secs));
                ctx_close.send_viewport_cmd(egui::ViewportCommand::Close);
                ctx_close.request_repaint();
            });
        }
        app
    }

    fn start_stream(&mut self, ctx: &egui::Context) {
        if self.stream_active.load(Ordering::SeqCst) {
            return;
        }
        let msg_id = self.state.next_uid("stream");
        self.stream_msg_id = msg_id.clone();
        self.state.current_messages_mut().push(simple_msg(
            &msg_id,
            AuthorRole::Ai,
            "## 50 updates/s ストリーミング受信中\n",
            "now",
            None,
        ));
        self.overlays.scroll_to_bottom_requested = true;

        self.stream_active.store(true, Ordering::SeqCst);
        let active_flag = Arc::clone(&self.stream_active);
        let q = Arc::clone(&self.stream_queue);
        let ctx_clone = ctx.clone();
        let space_id = self.state.active_space.clone();
        let channel_id = self.state.active_channel.clone();

        self.stream_handle = Some(std::thread::spawn(move || {
            let mut seq = 0u64;
            let tokens = [
                "トークン更新 ",
                "日本語CJK描画 ",
                "`coalesce<=32` ",
                "event-driven ",
                "scroll-anchor ",
                "安全境界確認。\n",
            ];
            let start = Instant::now();
            while active_flag.load(Ordering::SeqCst) {
                let text = tokens[(seq as usize) % tokens.len()];
                let delta = StreamDelta {
                    space_id: space_id.clone(),
                    channel_id: channel_id.clone(),
                    message_id: msg_id.clone(),
                    text_delta: text.to_string(),
                    is_final: false,
                    seq,
                    enqueued_at_us: start.elapsed().as_micros() as u64,
                };
                if let Ok(mut guard) = q.lock() {
                    guard.push(delta);
                }
                ctx_clone.request_repaint();
                seq += 1;
                std::thread::sleep(Duration::from_millis(20)); // 50 updates/sec
            }
        }));
    }

    fn stop_stream(&mut self) {
        self.stream_active.store(false, Ordering::SeqCst);
        if let Some(handle) = self.stream_handle.take() {
            let _ = handle.join();
        }
    }

    fn drain_stream_queue(&mut self) -> usize {
        let items = if let Ok(mut guard) = self.stream_queue.lock() {
            guard.drain_all()
        } else {
            Vec::new()
        };
        let n = items.len();
        if n == 0 {
            return 0;
        }
        let active_space = self.state.active_space.clone();
        let active_channel = self.state.active_channel.clone();
        let msgs = self.state.current_messages_mut();
        for item in items {
            if let Some(m) = msgs.iter_mut().rev().find(|m| m.id == item.message_id) {
                m.text.push_str(&item.text_delta);
                m.revision += 1;
            } else if item.space_id == active_space && item.channel_id == active_channel {
                msgs.push(simple_msg(
                    &item.message_id,
                    AuthorRole::Ai,
                    &item.text_delta,
                    "now",
                    None,
                ));
            }
        }
        n
    }

    fn write_bench_report(&mut self, scenario: &str) {
        let Some(out_path) = &self.cli.bench_out else {
            return;
        };
        let (q_max, q_pushed, q_coal, q_evict) = if let Ok(g) = self.stream_queue.lock() {
            (
                g.metrics.max_observed_len,
                g.metrics.total_pushed,
                g.metrics.total_coalesced,
                g.metrics.total_evicted,
            )
        } else {
            (0, 0, 0, 0)
        };
        let report = BenchReport {
            scenario: scenario.to_string(),
            renderer: self.cli.renderer.as_str().to_string(),
            fixture_count: self.state.current_messages().len(),
            first_interactive_ms: self.tracker.first_frame_ms.unwrap_or(0.0),
            frame_count: self.tracker.update_cpu_ms.len(),
            update_cpu_mean_ms: mean(&self.tracker.update_cpu_ms),
            update_cpu_p95_ms: percentile_95(&self.tracker.update_cpu_ms),
            update_cpu_max_ms: max_val(&self.tracker.update_cpu_ms),
            frame_interval_mean_ms: mean(&self.tracker.frame_intervals_ms),
            frame_interval_p95_ms: percentile_95(&self.tracker.frame_intervals_ms),
            frame_interval_max_ms: max_val(&self.tracker.frame_intervals_ms),
            max_visible_items: self.tracker.visible_counts.iter().copied().max().unwrap_or(0),
            min_visible_items: self.tracker.visible_counts.iter().copied().min().unwrap_or(0),
            total_virtual_height: self.virt.total_height(),
            queue_max_observed: q_max,
            queue_total_pushed: q_pushed,
            queue_total_coalesced: q_coal,
            queue_total_evicted: q_evict,
            scroll_anchor_preserved: self.tracker.scroll_anchor_ok,
            proportional_jp_font: self.font_info.proportional_jp.clone(),
            monospace_font: self.font_info.monospace_font.clone(),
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

impl Drop for SpacesV8App {
    fn drop(&mut self) {
        self.stop_stream();
    }
}

impl eframe::App for SpacesV8App {
    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        let ctx = &ui.ctx().clone();
        let frame_start = Instant::now();
        if let Some(prev) = self.tracker.last_frame_start {
            let interval_ms = frame_start.duration_since(prev).as_secs_f64() * 1000.0;
            self.tracker.frame_intervals_ms.push(interval_ms);
        }
        self.tracker.last_frame_start = Some(frame_start);

        let now = frame_start;
        self.drain_stream_queue();

        // Advance flyout state machine; only schedule repaint if a timer is pending.
        let next_flyout_wake = self.flyout.tick(now);

        // Drive automated benchmark scenarios before layout when active.
        match self.cli.bench_mode {
            BenchMode::Scroll10k if !self.tracker.finished => {
                let total_h = self.virt.total_height();
                let step = self.tracker.scroll_step;
                let max_steps = 150usize;
                if step < max_steps {
                    let t_norm = if step < max_steps / 2 {
                        step as f32 / (max_steps as f32 / 2.0)
                    } else {
                        1.0 - ((step - max_steps / 2) as f32 / (max_steps as f32 / 2.0))
                    };
                    let max_scroll = (total_h - self.overlays.last_viewport_h).max(1.0);
                    self.overlays.program_scroll_y = Some(max_scroll * t_norm);
                    self.tracker.scroll_step += 1;
                    ctx.request_repaint();
                } else {
                    // Verify scroll anchor preservation while scrolled midway
                    let mid_y = (total_h * 0.4).max(100.0);
                    let anchor = self.virt.capture_anchor(mid_y, self.overlays.last_viewport_h);
                    let msgs = self.state.current_messages_mut();
                    if let Some(last) = msgs.last_mut() {
                        last.text.push_str("\nAnchor test extra lines\nLine 2\nLine 3");
                        last.revision += 1;
                    }
                    let msgs_ro = self.state.current_messages().to_vec();
                    self.virt.sync_messages(&msgs_ro, self.overlays.last_content_w);
                    let restored = self.virt.resolve_anchor(&anchor, self.overlays.last_viewport_h);
                    self.tracker.scroll_anchor_ok = (restored - mid_y).abs() < 2.0;

                    self.tracker.finished = true;
                    self.write_bench_report("p03_scroll_10k");
                    ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                }
            }
            BenchMode::Stream50Hz if !self.tracker.finished => {
                let started = *self.tracker.bench_started_at.get_or_insert(now);
                if started.elapsed() >= Duration::from_secs_f64(3.2) {
                    self.stop_stream();
                    self.drain_stream_queue();
                    self.tracker.finished = true;
                    self.write_bench_report("p04_stream_50hz");
                    ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                }
            }
            _ => {}
        }

        let t = tokens_for(self.state.light);
        let stream_running = self.stream_active.load(Ordering::SeqCst);
        let q_len = self
            .stream_queue
            .lock()
            .map(|g| g.len())
            .unwrap_or(0);

        render_rail(ui, &mut self.state, &mut self.flyout, &mut self.overlays, t, now);
        render_channel_column(ui, &mut self.state, &mut self.overlays, t);
        render_right_panel(ui, &mut self.state, &mut self.overlays, t);

        let mut toggle_stream = false;
        let mut load_fixture: Option<usize> = None;
        render_main_area(
            ui,
            &mut self.state,
            &mut self.virt,
            &mut self.overlays,
            stream_running,
            q_len,
            &mut || toggle_stream = true,
            &mut |n| load_fixture = Some(n),
            t,
        );

        if toggle_stream {
            if stream_running {
                self.stop_stream();
            } else {
                self.start_stream(ctx);
            }
        }
        if let Some(count) = load_fixture {
            load_fixture_into_active(&mut self.state, &mut self.virt, count);
            self.overlays.scroll_to_bottom_requested = true;
            self.overlays
                .show_toast(format!("{count}件の可変長フィクスチャを読み込みました"));
        }

        render_home_flyout(ctx, &mut self.state, &mut self.flyout, &mut self.overlays, t, now);
        render_dialogs(ctx, &mut self.state, &mut self.overlays, t);
        render_toast(ctx, &mut self.overlays, t);

        let update_ms = frame_start.elapsed().as_secs_f64() * 1000.0;
        self.tracker.update_cpu_ms.push(update_ms);
        self.tracker
            .visible_counts
            .push(self.overlays.last_visible_count);

        if self.tracker.first_frame_ms.is_none() {
            let first_ms = self.tracker.process_start.elapsed().as_secs_f64() * 1000.0;
            self.tracker.first_frame_ms = Some(first_ms);
            println!("FIRST_FRAME_MS={first_ms:.3}");
            if self.cli.bench_mode == BenchMode::Launch && !self.tracker.finished {
                self.tracker.finished = true;
                self.write_bench_report("p02_launch");
                ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            }
        }

        if let Some(hold_secs) = self.cli.idle_hold_secs {
            if self.tracker.process_start.elapsed().as_secs_f64() >= hold_secs {
                ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            }
        }

        if let Some(deadline) = next_flyout_wake {
            let wait = deadline.saturating_duration_since(Instant::now());
            ctx.request_repaint_after(wait);
        }
        if let Some((_, toast_at)) = &self.overlays.toast {
            let elapsed = toast_at.elapsed();
            if elapsed < Duration::from_millis(2450) {
                ctx.request_repaint_after(Duration::from_millis(2450) - elapsed);
            }
        }
    }
}

fn main() -> eframe::Result<()> {
    let process_start = Instant::now();
    let cli = CliConfig::parse_args();

    let renderer = match cli.renderer {
        RendererKind::Glow => eframe::Renderer::Glow,
        RendererKind::Wgpu => eframe::Renderer::Wgpu,
    };

    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("aiagent-md / Spaces V8 (egui PoC)")
            .with_inner_size([1360.0, 860.0])
            .with_min_inner_size([720.0, 520.0]),
        renderer,
        ..Default::default()
    };

    let cli_for_app = cli.clone();
    eframe::run_native(
        "spaces-v8-egui",
        options,
        Box::new(move |cc| Ok(Box::new(SpacesV8App::new(cc, cli_for_app, process_start)))),
    )
}
