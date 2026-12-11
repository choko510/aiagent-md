//! Single source of truth for `aiagent-device` CLI launch arguments and parsing (R11-01).
//!
//! Both `aiagent-device.exe` (`device-service`) and `WindowsDeviceBridgeWorker`
//! (`client-device-bridge`) import this module so launch flags and argument parsing
//! can never drift.

use crate::protocol::LifecycleMode;
use thiserror::Error;

/// Canonical launch arguments for `LifecycleMode::Unified`.
pub const CANONICAL_UNIFIED_ARGS: &[&str] = &["--mode", "unified"];

/// Canonical launch arguments for `LifecycleMode::Headless`.
pub const CANONICAL_HEADLESS_ARGS: &[&str] = &["--mode", "headless"];

/// Usage string printed to stderr on CLI argument rejection (exit code 2).
pub const AGENT_CLI_USAGE: &str =
    "Usage: aiagent-device [--mode unified | --mode headless | --unified | --headless]";

/// Structured CLI argument error. All variants fail closed with exit code 2.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum CliError {
    #[error("lifecycle mode ui_only must never spawn aiagent-device")]
    UiOnlyNotSpawnable,
    #[error("missing value after --mode. {AGENT_CLI_USAGE}")]
    MissingModeValue,
    #[error(
        "unsupported --mode value '{0}' (expected 'unified' or 'headless'). {AGENT_CLI_USAGE}"
    )]
    InvalidModeValue(String),
    #[error("unsupported argument '{0}'. {AGENT_CLI_USAGE}")]
    UnknownArgument(String),
    #[error("conflicting lifecycle modes specified: {first:?} vs {second:?}. {AGENT_CLI_USAGE}")]
    ConflictingModes {
        first: LifecycleMode,
        second: LifecycleMode,
    },
}

/// Returns the canonical CLI arguments to spawn `aiagent-device.exe` for `mode`.
///
/// Fails closed with `CliError::UiOnlyNotSpawnable` for `LifecycleMode::UiOnly`.
pub fn canonical_launch_args(mode: LifecycleMode) -> Result<&'static [&'static str], CliError> {
    match mode {
        LifecycleMode::Unified => Ok(CANONICAL_UNIFIED_ARGS),
        LifecycleMode::Headless => Ok(CANONICAL_HEADLESS_ARGS),
        LifecycleMode::UiOnly => Err(CliError::UiOnlyNotSpawnable),
    }
}

/// Parses `aiagent-device` CLI arguments (excluding argv[0]).
///
/// - Empty args default to `LifecycleMode::Headless`.
/// - Canonical forms: `--mode unified`, `--mode headless`, `--mode=unified`, `--mode=headless`.
/// - Compatibility aliases: `--unified`, `--headless`.
/// - Rejects unknown flags, missing `--mode` values, `ui_only`/`ui-only`, and conflicting modes.
pub fn parse_agent_cli_args<I, S>(args: I) -> Result<LifecycleMode, CliError>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut iter = args.into_iter();
    let mut resolved: Option<LifecycleMode> = None;

    let mut apply_mode = |next: LifecycleMode| -> Result<(), CliError> {
        if let Some(prev) = resolved {
            if prev != next {
                return Err(CliError::ConflictingModes {
                    first: prev,
                    second: next,
                });
            }
        }
        resolved = Some(next);
        Ok(())
    };

    while let Some(raw) = iter.next() {
        let arg = raw.as_ref();
        match arg {
            "--unified" => apply_mode(LifecycleMode::Unified)?,
            "--headless" => apply_mode(LifecycleMode::Headless)?,
            "--mode" => {
                let Some(val) = iter.next() else {
                    return Err(CliError::MissingModeValue);
                };
                let parsed = parse_mode_value(val.as_ref())?;
                apply_mode(parsed)?;
            }
            _ if arg.starts_with("--mode=") => {
                let val = &arg["--mode=".len()..];
                if val.is_empty() {
                    return Err(CliError::MissingModeValue);
                }
                let parsed = parse_mode_value(val)?;
                apply_mode(parsed)?;
            }
            other => return Err(CliError::UnknownArgument(other.to_owned())),
        }
    }

    Ok(resolved.unwrap_or(LifecycleMode::Headless))
}

fn parse_mode_value(raw: &str) -> Result<LifecycleMode, CliError> {
    match raw {
        "unified" => Ok(LifecycleMode::Unified),
        "headless" => Ok(LifecycleMode::Headless),
        "ui_only" | "ui-only" => Err(CliError::UiOnlyNotSpawnable),
        other => Err(CliError::InvalidModeValue(other.to_owned())),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_args_round_trip() {
        let unified_args = canonical_launch_args(LifecycleMode::Unified).unwrap();
        assert_eq!(unified_args, &["--mode", "unified"]);
        assert_eq!(
            parse_agent_cli_args(unified_args).unwrap(),
            LifecycleMode::Unified
        );

        let headless_args = canonical_launch_args(LifecycleMode::Headless).unwrap();
        assert_eq!(headless_args, &["--mode", "headless"]);
        assert_eq!(
            parse_agent_cli_args(headless_args).unwrap(),
            LifecycleMode::Headless
        );

        assert_eq!(
            canonical_launch_args(LifecycleMode::UiOnly),
            Err(CliError::UiOnlyNotSpawnable)
        );
    }

    #[test]
    fn compat_aliases_and_empty_default() {
        assert_eq!(
            parse_agent_cli_args(Vec::<&str>::new()).unwrap(),
            LifecycleMode::Headless
        );
        assert_eq!(
            parse_agent_cli_args(["--unified"]).unwrap(),
            LifecycleMode::Unified
        );
        assert_eq!(
            parse_agent_cli_args(["--headless"]).unwrap(),
            LifecycleMode::Headless
        );
        assert_eq!(
            parse_agent_cli_args(["--mode=unified"]).unwrap(),
            LifecycleMode::Unified
        );
        assert_eq!(
            parse_agent_cli_args(["--mode=headless"]).unwrap(),
            LifecycleMode::Headless
        );
    }

    #[test]
    fn rejects_invalid_and_conflicting_args() {
        assert_eq!(
            parse_agent_cli_args(["--mode"]),
            Err(CliError::MissingModeValue)
        );
        assert_eq!(
            parse_agent_cli_args(["--mode="]),
            Err(CliError::MissingModeValue)
        );
        assert_eq!(
            parse_agent_cli_args(["--mode", "ui_only"]),
            Err(CliError::UiOnlyNotSpawnable)
        );
        assert_eq!(
            parse_agent_cli_args(["--mode=ui-only"]),
            Err(CliError::UiOnlyNotSpawnable)
        );
        assert_eq!(
            parse_agent_cli_args(["--mode", "bogus"]),
            Err(CliError::InvalidModeValue("bogus".to_owned()))
        );
        assert_eq!(
            parse_agent_cli_args(["--bogus"]),
            Err(CliError::UnknownArgument("--bogus".to_owned()))
        );
        assert_eq!(
            parse_agent_cli_args(["--unified", "--headless"]),
            Err(CliError::ConflictingModes {
                first: LifecycleMode::Unified,
                second: LifecycleMode::Headless,
            })
        );
    }
}
