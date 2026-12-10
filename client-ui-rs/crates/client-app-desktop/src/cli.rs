use std::fmt;
use std::path::PathBuf;

pub const EXPERIMENTAL_BADGE_TEXT: &str = "EXPERIMENTAL (Windows Native Preview)";
pub const READ_ONLY_APPROVAL_NOTICE: &str =
    "READ-ONLY CLIENT: Approvals, writes, DB & execution require Trusted Web Approval";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BenchMode {
    None,
    Launch,
    Scroll10k,
    SmokeBench,
}

#[derive(Clone)]
pub struct CliConfig {
    pub server_url: Option<String>,
    pub bearer_token: Option<String>,
    pub cookie: Option<String>,
    pub csrf_token: Option<String>,
    pub theme_dir: Option<PathBuf>,
    pub theme_file: Option<PathBuf>,
    pub fixture_count: Option<usize>,
    pub bench_mode: BenchMode,
    pub bench_out: Option<PathBuf>,
    pub idle_hold_secs: Option<f64>,
    pub offline_sample: bool,
    pub allow_legacy_default_sample: bool,
}

impl fmt::Debug for CliConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("CliConfig")
            .field("server_url", &self.server_url)
            .field(
                "bearer_token",
                &self.bearer_token.as_ref().map(|_| "<REDACTED>"),
            )
            .field("cookie", &self.cookie.as_ref().map(|_| "<REDACTED>"))
            .field(
                "csrf_token",
                &self.csrf_token.as_ref().map(|_| "<REDACTED>"),
            )
            .field("theme_dir", &self.theme_dir)
            .field("theme_file", &self.theme_file)
            .field("fixture_count", &self.fixture_count)
            .field("bench_mode", &self.bench_mode)
            .field("bench_out", &self.bench_out)
            .field("idle_hold_secs", &self.idle_hold_secs)
            .field("offline_sample", &self.offline_sample)
            .field(
                "allow_legacy_default_sample",
                &self.allow_legacy_default_sample,
            )
            .finish()
    }
}

impl Default for CliConfig {
    fn default() -> Self {
        Self {
            server_url: None,
            bearer_token: std::env::var("AIAGENT_CLIENT_TOKEN")
                .ok()
                .filter(|s| !s.trim().is_empty()),
            cookie: std::env::var("AIAGENT_CLIENT_COOKIE")
                .ok()
                .filter(|s| !s.trim().is_empty()),
            csrf_token: std::env::var("AIAGENT_CLIENT_CSRF")
                .ok()
                .filter(|s| !s.trim().is_empty()),
            theme_dir: None,
            theme_file: None,
            fixture_count: None,
            bench_mode: BenchMode::None,
            bench_out: None,
            idle_hold_secs: None,
            offline_sample: false,
            allow_legacy_default_sample: true,
        }
    }
}

impl CliConfig {
    /// Strict separation: sample data is NEVER loaded in live/product (`--server` / `--url`) mode.
    /// In CLI-parsed launches, sample data is only allowed when `--offline-sample`, `--bench*`,
    /// `--smoke-bench`, or `--fixture` is explicitly requested.
    pub fn should_load_sample_data(&self) -> bool {
        if self.server_url.is_some() {
            return false;
        }
        self.offline_sample
            || self.fixture_count.is_some()
            || self.bench_mode != BenchMode::None
            || self.allow_legacy_default_sample
    }

    pub fn is_product_mode(&self) -> bool {
        self.server_url.is_some() || !self.should_load_sample_data()
    }

    pub fn parse_args() -> Self {
        Self::parse_from(std::env::args().skip(1))
    }

    pub fn parse_from<I>(iter: I) -> Self
    where
        I: IntoIterator<Item = String>,
    {
        let mut cfg = Self {
            allow_legacy_default_sample: false,
            ..Self::default()
        };
        let mut args = iter.into_iter().peekable();
        while let Some(arg) = args.next() {
            match arg.as_str() {
                "--server" | "--url" => {
                    cfg.server_url = args.next();
                }
                "--token" => {
                    cfg.bearer_token = args.next();
                }
                "--cookie" => {
                    cfg.cookie = args.next();
                }
                "--csrf" => {
                    cfg.csrf_token = args.next();
                }
                "--theme-dir" => {
                    cfg.theme_dir = args.next().map(PathBuf::from);
                }
                "--theme-file" => {
                    cfg.theme_file = args.next().map(PathBuf::from);
                }
                "--offline-sample" => {
                    cfg.offline_sample = true;
                }
                "--fixture" => {
                    if let Some(val) = args.next() {
                        cfg.fixture_count = match val.as_str() {
                            "10k" | "10000" => Some(10_000),
                            "100" => Some(100),
                            other => other.parse::<usize>().ok(),
                        };
                    }
                }
                "--bench" => {
                    cfg.bench_mode = BenchMode::SmokeBench;
                    cfg.offline_sample = true;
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
                "--smoke-bench" => {
                    cfg.bench_mode = BenchMode::SmokeBench;
                    if let Some(next) = args.peek()
                        && !next.starts_with("--")
                    {
                        cfg.bench_out = args.next().map(PathBuf::from);
                    }
                }
                "--idle-hold-secs" => {
                    if let Some(val) = args.next() {
                        cfg.idle_hold_secs = val.parse::<f64>().ok();
                    }
                }
                _ => {}
            }
        }
        cfg
    }
}
