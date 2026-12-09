use serde::{Deserialize, Serialize};
use std::cmp::Ordering;
use std::fmt;
use std::str::FromStr;

pub const MAX_SEMVER_BYTES: usize = 256;
pub const MAX_REQ_CLAUSES: usize = 16;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SemVerError {
    Empty,
    TooLong,
    InvalidFormat(String),
    InvalidNumber(String),
    LeadingZero(String),
    InvalidPrerelease(String),
    InvalidBuild(String),
    InvalidRequirement(String),
    TooManyClauses,
}

impl fmt::Display for SemVerError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Empty => f.write_str("version string is empty"),
            Self::TooLong => write!(f, "version string exceeds {MAX_SEMVER_BYTES} bytes"),
            Self::InvalidFormat(msg) => write!(f, "invalid SemVer 2.0.0 format: {msg}"),
            Self::InvalidNumber(msg) => write!(f, "invalid numeric version component: {msg}"),
            Self::LeadingZero(msg) => write!(f, "leading zero forbidden in SemVer 2.0.0: {msg}"),
            Self::InvalidPrerelease(msg) => write!(f, "invalid prerelease identifier: {msg}"),
            Self::InvalidBuild(msg) => write!(f, "invalid build metadata identifier: {msg}"),
            Self::InvalidRequirement(msg) => write!(f, "invalid version requirement: {msg}"),
            Self::TooManyClauses => {
                write!(f, "version requirement exceeds {MAX_REQ_CLAUSES} clauses")
            }
        }
    }
}

impl std::error::Error for SemVerError {}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct SemVer {
    pub major: u64,
    pub minor: u64,
    pub patch: u64,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub pre: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub build: Vec<String>,
}

impl SemVer {
    pub fn new(major: u64, minor: u64, patch: u64) -> Self {
        Self {
            major,
            minor,
            patch,
            pre: Vec::new(),
            build: Vec::new(),
        }
    }

    pub fn parse(input: &str) -> Result<Self, SemVerError> {
        parse_semver(input)
    }

    pub fn is_prerelease(&self) -> bool {
        !self.pre.is_empty()
    }

    /// SemVer 2.0.0 §11 precedence comparison (ignores build metadata).
    pub fn cmp_precedence(&self, other: &Self) -> Ordering {
        self.major
            .cmp(&other.major)
            .then_with(|| self.minor.cmp(&other.minor))
            .then_with(|| self.patch.cmp(&other.patch))
            .then_with(|| cmp_prerelease(&self.pre, &other.pre))
    }
}

impl Ord for SemVer {
    fn cmp(&self, other: &Self) -> Ordering {
        self.cmp_precedence(other)
            .then_with(|| self.build.cmp(&other.build))
    }
}

impl PartialOrd for SemVer {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl fmt::Display for SemVer {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}.{}.{}", self.major, self.minor, self.patch)?;
        if !self.pre.is_empty() {
            f.write_str("-")?;
            for (idx, part) in self.pre.iter().enumerate() {
                if idx > 0 {
                    f.write_str(".")?;
                }
                f.write_str(part)?;
            }
        }
        if !self.build.is_empty() {
            f.write_str("+")?;
            for (idx, part) in self.build.iter().enumerate() {
                if idx > 0 {
                    f.write_str(".")?;
                }
                f.write_str(part)?;
            }
        }
        Ok(())
    }
}

impl FromStr for SemVer {
    type Err = SemVerError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        parse_semver(s)
    }
}

fn is_all_ascii_digits(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}

fn cmp_numeric_str(a: &str, b: &str) -> Ordering {
    a.len().cmp(&b.len()).then_with(|| a.cmp(b))
}

fn cmp_prerelease(a: &[String], b: &[String]) -> Ordering {
    match (a.is_empty(), b.is_empty()) {
        (true, true) => Ordering::Equal,
        (true, false) => Ordering::Greater,
        (false, true) => Ordering::Less,
        (false, false) => {
            for (lhs, rhs) in a.iter().zip(b.iter()) {
                let ord = match (is_all_ascii_digits(lhs), is_all_ascii_digits(rhs)) {
                    (true, true) => cmp_numeric_str(lhs, rhs),
                    (true, false) => Ordering::Less,
                    (false, true) => Ordering::Greater,
                    (false, false) => lhs.cmp(rhs),
                };
                if ord != Ordering::Equal {
                    return ord;
                }
            }
            a.len().cmp(&b.len())
        }
    }
}

fn parse_core_uint(part: &str, label: &str) -> Result<u64, SemVerError> {
    if part.is_empty() {
        return Err(SemVerError::InvalidNumber(format!("{label} is empty")));
    }
    if !part.bytes().all(|b| b.is_ascii_digit()) {
        return Err(SemVerError::InvalidNumber(format!(
            "{label} '{part}' contains non-digit characters"
        )));
    }
    if part.len() > 1 && part.starts_with('0') {
        return Err(SemVerError::LeadingZero(format!("{label} '{part}'")));
    }
    part.parse::<u64>()
        .map_err(|_| SemVerError::InvalidNumber(format!("{label} '{part}' overflows u64")))
}

fn is_valid_ident_chars(s: &str) -> bool {
    !s.is_empty()
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-')
}

/// Strictly parses a SemVer 2.0.0 version string (`MAJOR.MINOR.PATCH[-PRE][+BUILD]`).
pub fn parse_semver(input: &str) -> Result<SemVer, SemVerError> {
    if input.is_empty() {
        return Err(SemVerError::Empty);
    }
    if input.len() > MAX_SEMVER_BYTES {
        return Err(SemVerError::TooLong);
    }
    if input.bytes().any(|b| b.is_ascii_whitespace()) {
        return Err(SemVerError::InvalidFormat(
            "whitespace is not allowed in SemVer 2.0.0".to_string(),
        ));
    }

    let (without_build, build) = match input.split_once('+') {
        Some((head, build_raw)) => {
            if build_raw.is_empty() {
                return Err(SemVerError::InvalidBuild(
                    "build metadata cannot be empty after '+'".to_string(),
                ));
            }
            let mut build_parts = Vec::new();
            for part in build_raw.split('.') {
                if !is_valid_ident_chars(part) {
                    return Err(SemVerError::InvalidBuild(format!(
                        "invalid build identifier '{part}'"
                    )));
                }
                build_parts.push(part.to_string());
            }
            (head, build_parts)
        }
        None => (input, Vec::new()),
    };

    let (core, pre) = match without_build.split_once('-') {
        Some((head, pre_raw)) => {
            if pre_raw.is_empty() {
                return Err(SemVerError::InvalidPrerelease(
                    "prerelease cannot be empty after '-'".to_string(),
                ));
            }
            let mut pre_parts = Vec::new();
            for part in pre_raw.split('.') {
                if !is_valid_ident_chars(part) {
                    return Err(SemVerError::InvalidPrerelease(format!(
                        "invalid prerelease identifier '{part}'"
                    )));
                }
                if is_all_ascii_digits(part) && part.len() > 1 && part.starts_with('0') {
                    return Err(SemVerError::LeadingZero(format!(
                        "numeric prerelease identifier '{part}'"
                    )));
                }
                pre_parts.push(part.to_string());
            }
            (head, pre_parts)
        }
        None => (without_build, Vec::new()),
    };

    let mut core_parts = core.split('.');
    let major_s = core_parts
        .next()
        .ok_or_else(|| SemVerError::InvalidFormat("missing major".to_string()))?;
    let minor_s = core_parts
        .next()
        .ok_or_else(|| SemVerError::InvalidFormat("missing minor".to_string()))?;
    let patch_s = core_parts
        .next()
        .ok_or_else(|| SemVerError::InvalidFormat("missing patch".to_string()))?;
    if core_parts.next().is_some() {
        return Err(SemVerError::InvalidFormat(
            "expected exactly 3 numeric core components (MAJOR.MINOR.PATCH)".to_string(),
        ));
    }

    let major = parse_core_uint(major_s, "major")?;
    let minor = parse_core_uint(minor_s, "minor")?;
    let patch = parse_core_uint(patch_s, "patch")?;

    Ok(SemVer {
        major,
        minor,
        patch,
        pre,
        build,
    })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ComparatorOp {
    Exact,
    Gt,
    Gte,
    Lt,
    Lte,
    Caret,
    Tilde,
    Any,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Comparator {
    pub op: ComparatorOp,
    pub version: Option<SemVer>,
}

impl Comparator {
    fn matches_precedence(&self, v: &SemVer) -> bool {
        let Some(ref target) = self.version else {
            return self.op == ComparatorOp::Any;
        };
        match self.op {
            ComparatorOp::Any => true,
            ComparatorOp::Exact => v.cmp_precedence(target) == Ordering::Equal,
            ComparatorOp::Gt => v.cmp_precedence(target) == Ordering::Greater,
            ComparatorOp::Gte => matches!(
                v.cmp_precedence(target),
                Ordering::Greater | Ordering::Equal
            ),
            ComparatorOp::Lt => v.cmp_precedence(target) == Ordering::Less,
            ComparatorOp::Lte => {
                matches!(v.cmp_precedence(target), Ordering::Less | Ordering::Equal)
            }
            ComparatorOp::Caret => {
                if v.cmp_precedence(target) == Ordering::Less {
                    return false;
                }
                let upper = if target.major > 0 {
                    SemVer::new(target.major.saturating_add(1), 0, 0)
                } else if target.minor > 0 {
                    SemVer::new(0, target.minor.saturating_add(1), 0)
                } else {
                    SemVer::new(0, 0, target.patch.saturating_add(1))
                };
                v.cmp_precedence(&upper) == Ordering::Less
            }
            ComparatorOp::Tilde => {
                if v.cmp_precedence(target) == Ordering::Less {
                    return false;
                }
                let upper = SemVer::new(target.major, target.minor.saturating_add(1), 0);
                v.cmp_precedence(&upper) == Ordering::Less
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct VersionReq {
    pub comparators: Vec<Comparator>,
}

impl VersionReq {
    pub fn parse(input: &str) -> Result<Self, SemVerError> {
        parse_version_req(input)
    }

    pub fn matches(&self, version: &SemVer) -> bool {
        matches_req(version, self)
    }
}

impl FromStr for VersionReq {
    type Err = SemVerError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        parse_version_req(s)
    }
}

pub fn parse_version_req(input: &str) -> Result<VersionReq, SemVerError> {
    let trimmed = input.trim();
    if trimmed.is_empty() {
        return Err(SemVerError::InvalidRequirement(
            "version requirement is empty".to_string(),
        ));
    }
    if trimmed.len() > MAX_SEMVER_BYTES * 2 {
        return Err(SemVerError::TooLong);
    }

    let mut comparators = Vec::new();
    for raw_clause in trimmed.split(',') {
        let clause = raw_clause.trim();
        if clause.is_empty() {
            return Err(SemVerError::InvalidRequirement(
                "empty clause in comma-separated requirement".to_string(),
            ));
        }
        if comparators.len() >= MAX_REQ_CLAUSES {
            return Err(SemVerError::TooManyClauses);
        }

        if clause == "*" {
            comparators.push(Comparator {
                op: ComparatorOp::Any,
                version: None,
            });
            continue;
        }

        let (op, rest) = if let Some(r) = clause.strip_prefix(">=") {
            (ComparatorOp::Gte, r)
        } else if let Some(r) = clause.strip_prefix("<=") {
            (ComparatorOp::Lte, r)
        } else if let Some(r) = clause.strip_prefix('>') {
            (ComparatorOp::Gt, r)
        } else if let Some(r) = clause.strip_prefix('<') {
            (ComparatorOp::Lt, r)
        } else if let Some(r) = clause.strip_prefix('^') {
            (ComparatorOp::Caret, r)
        } else if let Some(r) = clause.strip_prefix('~') {
            (ComparatorOp::Tilde, r)
        } else if let Some(r) = clause.strip_prefix('=') {
            (ComparatorOp::Exact, r)
        } else {
            (ComparatorOp::Exact, clause)
        };

        let ver = parse_semver(rest.trim())?;
        comparators.push(Comparator {
            op,
            version: Some(ver),
        });
    }

    if comparators.is_empty() {
        return Err(SemVerError::InvalidRequirement(
            "no comparators parsed".to_string(),
        ));
    }

    Ok(VersionReq { comparators })
}

/// Evaluates whether `version` satisfies all AND-ed clauses in `req`.
///
/// Prerelease versions only match if at least one comparator in `req` specifies a
/// prerelease tag on the same `(major, minor, patch)` tuple (standard SemVer 2.0.0 range rule).
pub fn matches_req(version: &SemVer, req: &VersionReq) -> bool {
    if req.comparators.is_empty() {
        return false;
    }

    if version.is_prerelease() {
        let pre_allowed = req.comparators.iter().any(|c| {
            c.version.as_ref().is_some_and(|tv| {
                tv.is_prerelease()
                    && tv.major == version.major
                    && tv.minor == version.minor
                    && tv.patch == version.patch
            })
        });
        if !pre_allowed {
            return false;
        }
    }

    req.comparators.iter().all(|c| c.matches_precedence(version))
}

pub fn matches_req_str(version: &str, req: &str) -> Result<bool, SemVerError> {
    let v = parse_semver(version)?;
    let r = parse_version_req(req)?;
    Ok(matches_req(&v, &r))
}

/// Returns `true` for legacy non-SemVer 0064/v1 release version strings (e.g. `"v1"`, `"1.0"`,
/// `"2026.01.01"`, `"r1"`) that should be flagged `legacy_v1_compat` on read rather than accepted
/// as strict SemVer 2.0.0 for newly ingested v2 releases.
pub fn is_legacy_v1_version(input: &str) -> bool {
    if input.is_empty() || input.len() > 128 {
        return false;
    }
    if !input
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'+'))
    {
        return false;
    }
    parse_semver(input).is_err()
}
