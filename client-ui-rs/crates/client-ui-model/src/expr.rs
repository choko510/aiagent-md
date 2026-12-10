use crate::types::MAX_STRING_BYTES_UTF8;
use crate::validator::has_unsafe_control_char;
use serde::{Deserialize, Serialize};
use serde_json::{Number, Value};
use std::fmt;

/// Authoritative ADR-044 bounded expression limits.
pub const MAX_EXPR_DEPTH: usize = 4;
pub const MAX_EXPR_NODES: usize = 16;
pub const MAX_EXPR_OPS_PER_RENDER: usize = 2048;
pub const MAX_COLLECTION_ITEMS: usize = 256;
pub const MAX_REF_SEGMENTS: usize = 8;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExprError {
    MaxDepthExceeded { depth: usize, max: usize },
    MaxNodesExceeded { nodes: usize, max: usize },
    BudgetExceeded { ops: usize, max: usize },
    StringTooLarge { bytes: usize, max: usize },
    CollectionLimitExceeded { items: usize, max: usize },
    UnsafeRefPath(String),
    UnsafeControlChar,
    NonFiniteNumber,
    InvalidAst(String),
}

impl fmt::Display for ExprError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::MaxDepthExceeded { depth, max } => {
                write!(f, "expression depth {depth} exceeds max {max}")
            }
            Self::MaxNodesExceeded { nodes, max } => {
                write!(f, "expression node count {nodes} exceeds max {max}")
            }
            Self::BudgetExceeded { ops, max } => {
                write!(f, "expression eval budget exceeded ({ops} > {max})")
            }
            Self::StringTooLarge { bytes, max } => {
                write!(
                    f,
                    "expression string output {bytes} exceeds {max} UTF-8 bytes"
                )
            }
            Self::CollectionLimitExceeded { items, max } => {
                write!(f, "collection size {items} exceeds max {max}")
            }
            Self::UnsafeRefPath(path) => write!(f, "unsafe or forbidden ref path: {path}"),
            Self::UnsafeControlChar => {
                f.write_str("unsafe control or bidi character in expression")
            }
            Self::NonFiniteNumber => f.write_str("non-finite number in expression"),
            Self::InvalidAst(msg) => write!(f, "invalid expression AST: {msg}"),
        }
    }
}

impl std::error::Error for ExprError {}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ExprStats {
    pub depth: usize,
    pub node_count: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EvalBudget {
    pub ops_used: usize,
    pub max_ops: usize,
}

impl Default for EvalBudget {
    fn default() -> Self {
        Self::new(MAX_EXPR_OPS_PER_RENDER)
    }
}

impl EvalBudget {
    pub fn new(max_ops: usize) -> Self {
        Self {
            ops_used: 0,
            max_ops,
        }
    }

    pub fn remaining(&self) -> usize {
        self.max_ops.saturating_sub(self.ops_used)
    }

    pub fn consume(&mut self, ops: usize) -> Result<(), ExprError> {
        let next = self.ops_used.saturating_add(ops);
        if next > self.max_ops {
            return Err(ExprError::BudgetExceeded {
                ops: next,
                max: self.max_ops,
            });
        }
        self.ops_used = next;
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum ExprAst {
    Lit {
        value: Value,
    },
    Ref {
        path: String,
    },
    Eq {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Ne {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Lt {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Lte {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Gt {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Gte {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    And {
        args: Vec<ExprAst>,
    },
    Or {
        args: Vec<ExprAst>,
    },
    Not {
        arg: Box<ExprAst>,
    },
    If {
        cond: Box<ExprAst>,
        #[serde(rename = "then")]
        then_branch: Box<ExprAst>,
        #[serde(rename = "else")]
        else_branch: Box<ExprAst>,
    },
    Coalesce {
        args: Vec<ExprAst>,
    },
    Len {
        arg: Box<ExprAst>,
    },
    Add {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Sub {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Mul {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Div {
        left: Box<ExprAst>,
        right: Box<ExprAst>,
    },
    Concat {
        args: Vec<ExprAst>,
    },
    Format {
        template: String,
        args: Vec<ExprAst>,
    },
    In {
        item: Box<ExprAst>,
        collection: Box<ExprAst>,
    },
}

const FORBIDDEN_EXACT_SEGMENTS: &[&str] = &[
    "auth",
    "authentication",
    "authorization",
    "process",
    "env",
    "secret",
    "secrets",
    "credential",
    "credentials",
    "token",
    "tokens",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "cookie",
    "cookies",
    "privatekey",
    "private_key",
    "__proto__",
    "prototype",
    "constructor",
];

const FORBIDDEN_SUBSTRING_KEYWORDS: &[&str] = &[
    "__proto__",
    "prototype",
    "constructor",
    "secret",
    "credential",
    "token",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "cookie",
    "privatekey",
    "private_key",
];

/// Strict allowlist path validation for `ExprAst::Ref`.
///
/// Format: `^[A-Za-z][A-Za-z0-9_]{0,63}(\.[A-Za-z0-9_]{1,64}){0,7}$`
/// Rejects `..`, prototype traversal (`__proto__`, `constructor`, `prototype`),
/// and sensitive roots/segments (`secret.*`, `auth.*`, `credential.*`, `token.*`, etc.).
pub fn is_safe_expr_ref_path(path: &str) -> bool {
    if path.is_empty() || path.len() > 256 {
        return false;
    }
    if path.contains("..") || path.contains("${") || path.contains("{{") {
        return false;
    }
    let lower = path.to_ascii_lowercase();
    if lower.contains("eval(") {
        return false;
    }
    let segments: Vec<&str> = path.split('.').collect();
    if segments.is_empty() || segments.len() > MAX_REF_SEGMENTS {
        return false;
    }
    for (idx, seg) in segments.iter().enumerate() {
        if seg.is_empty() || seg.len() > 64 {
            return false;
        }
        let bytes = seg.as_bytes();
        if idx == 0 {
            if !bytes[0].is_ascii_alphabetic()
                || !bytes[1..]
                    .iter()
                    .all(|b| b.is_ascii_alphanumeric() || *b == b'_')
            {
                return false;
            }
        } else if !bytes
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || *b == b'_')
        {
            return false;
        }
        let seg_lower = seg.to_ascii_lowercase();
        if FORBIDDEN_EXACT_SEGMENTS.contains(&seg_lower.as_str())
            || seg_lower.starts_with("auth_")
            || seg_lower.ends_with("_auth")
            || FORBIDDEN_SUBSTRING_KEYWORDS
                .iter()
                .any(|kw| seg_lower.contains(kw))
        {
            return false;
        }
    }
    true
}

/// Iterative literal JSON value validation (zero recursion).
fn validate_lit_value_iterative(root: &Value) -> Result<(), ExprError> {
    let mut stack: Vec<(&Value, usize)> = Vec::with_capacity(8);
    stack.push((root, 1));
    while let Some((val, depth)) = stack.pop() {
        if depth > 8 {
            return Err(ExprError::InvalidAst(
                "literal JSON nesting exceeds safety depth 8".to_string(),
            ));
        }
        match val {
            Value::Null | Value::Bool(_) => {}
            Value::Number(n) => {
                if let Some(f) = n.as_f64()
                    && !f.is_finite()
                {
                    return Err(ExprError::NonFiniteNumber);
                }
            }
            Value::String(s) => {
                if has_unsafe_control_char(s) {
                    return Err(ExprError::UnsafeControlChar);
                }
                if s.len() > MAX_STRING_BYTES_UTF8 {
                    return Err(ExprError::StringTooLarge {
                        bytes: s.len(),
                        max: MAX_STRING_BYTES_UTF8,
                    });
                }
            }
            Value::Array(arr) => {
                if arr.len() > MAX_COLLECTION_ITEMS {
                    return Err(ExprError::CollectionLimitExceeded {
                        items: arr.len(),
                        max: MAX_COLLECTION_ITEMS,
                    });
                }
                for item in arr {
                    stack.push((item, depth + 1));
                }
            }
            Value::Object(map) => {
                if map.len() > MAX_COLLECTION_ITEMS {
                    return Err(ExprError::CollectionLimitExceeded {
                        items: map.len(),
                        max: MAX_COLLECTION_ITEMS,
                    });
                }
                for (k, v) in map {
                    if has_unsafe_control_char(k) {
                        return Err(ExprError::UnsafeControlChar);
                    }
                    if k.len() > MAX_STRING_BYTES_UTF8 {
                        return Err(ExprError::StringTooLarge {
                            bytes: k.len(),
                            max: MAX_STRING_BYTES_UTF8,
                        });
                    }
                    stack.push((v, depth + 1));
                }
            }
        }
    }
    Ok(())
}

/// Iterative `ExprAst` validator enforcing exact `ADR-044` limits (ZERO recursion).
pub fn validate_expr(ast: &ExprAst) -> Result<ExprStats, ExprError> {
    let mut stack: Vec<(&ExprAst, usize)> = Vec::with_capacity(MAX_EXPR_NODES);
    stack.push((ast, 1));

    let mut max_depth = 0usize;
    let mut node_count = 0usize;

    while let Some((node, depth)) = stack.pop() {
        if depth > MAX_EXPR_DEPTH {
            return Err(ExprError::MaxDepthExceeded {
                depth,
                max: MAX_EXPR_DEPTH,
            });
        }
        node_count += 1;
        if node_count > MAX_EXPR_NODES {
            return Err(ExprError::MaxNodesExceeded {
                nodes: node_count,
                max: MAX_EXPR_NODES,
            });
        }
        if depth > max_depth {
            max_depth = depth;
        }

        match node {
            ExprAst::Lit { value } => {
                validate_lit_value_iterative(value)?;
            }
            ExprAst::Ref { path } => {
                if !is_safe_expr_ref_path(path) {
                    return Err(ExprError::UnsafeRefPath(path.clone()));
                }
            }
            ExprAst::Eq { left, right }
            | ExprAst::Ne { left, right }
            | ExprAst::Lt { left, right }
            | ExprAst::Lte { left, right }
            | ExprAst::Gt { left, right }
            | ExprAst::Gte { left, right }
            | ExprAst::Add { left, right }
            | ExprAst::Sub { left, right }
            | ExprAst::Mul { left, right }
            | ExprAst::Div { left, right } => {
                stack.push((right, depth + 1));
                stack.push((left, depth + 1));
            }
            ExprAst::In { item, collection } => {
                stack.push((collection, depth + 1));
                stack.push((item, depth + 1));
            }
            ExprAst::Not { arg } | ExprAst::Len { arg } => {
                stack.push((arg, depth + 1));
            }
            ExprAst::If {
                cond,
                then_branch,
                else_branch,
            } => {
                stack.push((else_branch, depth + 1));
                stack.push((then_branch, depth + 1));
                stack.push((cond, depth + 1));
            }
            ExprAst::And { args }
            | ExprAst::Or { args }
            | ExprAst::Coalesce { args }
            | ExprAst::Concat { args } => {
                if args.is_empty() {
                    return Err(ExprError::InvalidAst(
                        "variadic expression op requires at least 1 arg".to_string(),
                    ));
                }
                for child in args.iter().rev() {
                    stack.push((child, depth + 1));
                }
            }
            ExprAst::Format { template, args } => {
                if has_unsafe_control_char(template) {
                    return Err(ExprError::UnsafeControlChar);
                }
                if template.len() > MAX_STRING_BYTES_UTF8 {
                    return Err(ExprError::StringTooLarge {
                        bytes: template.len(),
                        max: MAX_STRING_BYTES_UTF8,
                    });
                }
                for child in args.iter().rev() {
                    stack.push((child, depth + 1));
                }
            }
        }
    }

    Ok(ExprStats {
        depth: max_depth,
        node_count,
    })
}

/// Iteratively pre-validates depth and node count on a raw JSON `Value` before deserializing
/// into `ExprAst` (prevents recursive stack overflow on untrusted deeply-nested JSON).
pub fn parse_expr_value(val: &Value) -> Result<ExprAst, ExprError> {
    let mut stack: Vec<(&Value, usize)> = Vec::with_capacity(MAX_EXPR_NODES);
    stack.push((val, 1));
    let mut node_count = 0usize;

    while let Some((cur, depth)) = stack.pop() {
        if depth > MAX_EXPR_DEPTH {
            return Err(ExprError::MaxDepthExceeded {
                depth,
                max: MAX_EXPR_DEPTH,
            });
        }
        node_count += 1;
        if node_count > MAX_EXPR_NODES {
            return Err(ExprError::MaxNodesExceeded {
                nodes: node_count,
                max: MAX_EXPR_NODES,
            });
        }

        let obj = cur.as_object().ok_or_else(|| {
            ExprError::InvalidAst("expression node must be a JSON object".to_string())
        })?;
        let op = obj.get("op").and_then(Value::as_str).ok_or_else(|| {
            ExprError::InvalidAst("expression node requires string 'op'".to_string())
        })?;

        match op {
            "lit" => {
                if obj.len() != 2 || !obj.contains_key("value") {
                    return Err(ExprError::InvalidAst(
                        "lit expects exact keys: op, value".to_string(),
                    ));
                }
            }
            "ref" => {
                if obj.len() != 2 || !obj.get("path").is_some_and(Value::is_string) {
                    return Err(ExprError::InvalidAst(
                        "ref expects exact keys: op, path (string)".to_string(),
                    ));
                }
            }
            "eq" | "ne" | "lt" | "lte" | "gt" | "gte" | "add" | "sub" | "mul" | "div" => {
                if obj.len() != 3 || !obj.contains_key("left") || !obj.contains_key("right") {
                    return Err(ExprError::InvalidAst(format!(
                        "{op} expects exact keys: op, left, right"
                    )));
                }
                stack.push((&obj["right"], depth + 1));
                stack.push((&obj["left"], depth + 1));
            }
            "in" => {
                if obj.len() != 3 || !obj.contains_key("item") || !obj.contains_key("collection") {
                    return Err(ExprError::InvalidAst(
                        "in expects exact keys: op, item, collection".to_string(),
                    ));
                }
                stack.push((&obj["collection"], depth + 1));
                stack.push((&obj["item"], depth + 1));
            }
            "not" | "len" => {
                if obj.len() != 2 || !obj.contains_key("arg") {
                    return Err(ExprError::InvalidAst(format!(
                        "{op} expects exact keys: op, arg"
                    )));
                }
                stack.push((&obj["arg"], depth + 1));
            }
            "if" => {
                if obj.len() != 4
                    || !obj.contains_key("cond")
                    || !obj.contains_key("then")
                    || !obj.contains_key("else")
                {
                    return Err(ExprError::InvalidAst(
                        "if expects exact keys: op, cond, then, else".to_string(),
                    ));
                }
                stack.push((&obj["else"], depth + 1));
                stack.push((&obj["then"], depth + 1));
                stack.push((&obj["cond"], depth + 1));
            }
            "and" | "or" | "coalesce" | "concat" => {
                if obj.len() != 2 {
                    return Err(ExprError::InvalidAst(format!(
                        "{op} expects exact keys: op, args"
                    )));
                }
                let args = obj
                    .get("args")
                    .and_then(Value::as_array)
                    .ok_or_else(|| ExprError::InvalidAst(format!("{op}.args must be array")))?;
                if args.is_empty() {
                    return Err(ExprError::InvalidAst(format!(
                        "{op}.args must be non-empty"
                    )));
                }
                for child in args.iter().rev() {
                    stack.push((child, depth + 1));
                }
            }
            "format" => {
                if obj.len() != 3
                    || !obj.get("template").is_some_and(Value::is_string)
                    || !obj.contains_key("args")
                {
                    return Err(ExprError::InvalidAst(
                        "format expects exact keys: op, template (string), args (array)"
                            .to_string(),
                    ));
                }
                let args = obj.get("args").and_then(Value::as_array).ok_or_else(|| {
                    ExprError::InvalidAst("format.args must be array".to_string())
                })?;
                for child in args.iter().rev() {
                    stack.push((child, depth + 1));
                }
            }
            _ => {
                return Err(ExprError::InvalidAst(format!(
                    "unsupported expression op '{op}'"
                )));
            }
        }
    }

    let ast: ExprAst =
        serde_json::from_value(val.clone()).map_err(|e| ExprError::InvalidAst(e.to_string()))?;
    validate_expr(&ast)?;
    Ok(ast)
}

#[derive(Clone, Copy)]
enum UnaryOp {
    Not,
    Len,
}

#[derive(Clone, Copy)]
enum BinaryOp {
    Eq,
    Ne,
    Lt,
    Lte,
    Gt,
    Gte,
    Add,
    Sub,
    Mul,
    Div,
    In,
}

enum EvalFrame<'a> {
    Eval(&'a ExprAst),
    ApplyUnary(UnaryOp),
    ApplyBinary(BinaryOp),
    IfBranch {
        then_branch: &'a ExprAst,
        else_branch: &'a ExprAst,
    },
    AndRest(&'a [ExprAst]),
    OrRest(&'a [ExprAst]),
    CoalesceRest(&'a [ExprAst]),
    ApplyConcat(usize),
    ApplyFormat {
        template: &'a str,
        argc: usize,
    },
}

fn is_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f.is_finite() && f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(m) => !m.is_empty(),
    }
}

fn resolve_ref_path(context: &Value, path: &str) -> Value {
    let mut cur = context;
    for seg in path.split('.') {
        match cur {
            Value::Object(map) => match map.get(seg) {
                Some(next) => cur = next,
                None => return Value::Null,
            },
            Value::Array(arr) => {
                if arr.len() > MAX_COLLECTION_ITEMS {
                    return Value::Null;
                }
                match seg.parse::<usize>().ok().and_then(|idx| arr.get(idx)) {
                    Some(next) => cur = next,
                    None => return Value::Null,
                }
            }
            _ => return Value::Null,
        }
    }
    cur.clone()
}

fn as_finite_f64(v: &Value) -> Option<f64> {
    v.as_f64().filter(|f| f.is_finite())
}

fn number_from_finite_f64(f: f64) -> Value {
    if !f.is_finite() {
        return Value::Null;
    }
    let normalized = if f == 0.0 { 0.0 } else { f };
    if normalized.fract() == 0.0
        && (-9_007_199_254_740_992.0..=9_007_199_254_740_992.0).contains(&normalized)
    {
        return Value::Number(Number::from(normalized as i64));
    }
    Number::from_f64(normalized)
        .map(Value::Number)
        .unwrap_or(Value::Null)
}

fn values_equal(lhs: &Value, rhs: &Value) -> bool {
    match (lhs, rhs) {
        (Value::Number(_), Value::Number(_)) => {
            matches!((as_finite_f64(lhs), as_finite_f64(rhs)), (Some(a), Some(b)) if a == b)
        }
        _ => lhs == rhs,
    }
}

fn compare_ordered(lhs: &Value, rhs: &Value) -> Option<std::cmp::Ordering> {
    match (lhs, rhs) {
        (Value::Number(_), Value::Number(_)) => {
            let a = as_finite_f64(lhs)?;
            let b = as_finite_f64(rhs)?;
            a.partial_cmp(&b)
        }
        (Value::String(a), Value::String(b)) => Some(a.cmp(b)),
        _ => None,
    }
}

fn value_to_plain_text(v: &Value) -> String {
    match v {
        Value::Null => String::new(),
        Value::Bool(b) => if *b { "true" } else { "false" }.to_string(),
        Value::Number(n) => {
            if let Some(f) = n.as_f64()
                && !f.is_finite()
            {
                return String::new();
            }
            n.to_string()
        }
        Value::String(s) => s.clone(),
        Value::Array(_) | Value::Object(_) => String::new(),
    }
}

fn push_bounded(out: &mut String, piece: &str) -> Result<(), ExprError> {
    let next_len = out.len().saturating_add(piece.len());
    if next_len > MAX_STRING_BYTES_UTF8 {
        return Err(ExprError::StringTooLarge {
            bytes: next_len,
            max: MAX_STRING_BYTES_UTF8,
        });
    }
    out.push_str(piece);
    Ok(())
}

fn format_bounded(template: &str, args: &[Value]) -> Result<String, ExprError> {
    let mut out = String::new();
    let bytes = template.as_bytes();
    let mut i = 0usize;
    let mut auto_idx = 0usize;

    while i < bytes.len() {
        if bytes[i] == b'{' {
            if i + 1 < bytes.len() && bytes[i + 1] == b'{' {
                push_bounded(&mut out, "{")?;
                i += 2;
                continue;
            }
            if let Some(rel_end) = template[i + 1..].find('}') {
                let inner = &template[i + 1..i + 1 + rel_end];
                let arg_opt = if inner.is_empty() {
                    let idx = auto_idx;
                    auto_idx += 1;
                    args.get(idx)
                } else if inner.bytes().all(|b| b.is_ascii_digit()) {
                    inner.parse::<usize>().ok().and_then(|idx| args.get(idx))
                } else {
                    None
                };
                if let Some(val) = arg_opt {
                    let text = value_to_plain_text(val);
                    push_bounded(&mut out, &text)?;
                }
                i = i + 1 + rel_end + 1;
                continue;
            }
        } else if bytes[i] == b'}' && i + 1 < bytes.len() && bytes[i + 1] == b'}' {
            push_bounded(&mut out, "}")?;
            i += 2;
            continue;
        }

        let ch = template[i..].chars().next().unwrap_or('\0');
        let mut buf = [0u8; 4];
        let s = ch.encode_utf8(&mut buf);
        push_bounded(&mut out, s)?;
        i += ch.len_utf8();
    }

    Ok(out)
}

/// Iterative bounded `ExprAst` evaluator (ZERO recursion, explicit work + value stacks).
pub fn eval_expr(
    ast: &ExprAst,
    context: &Value,
    budget: &mut EvalBudget,
) -> Result<Value, ExprError> {
    validate_expr(ast)?;

    let mut work: Vec<EvalFrame<'_>> = Vec::with_capacity(MAX_EXPR_NODES * 2);
    let mut values: Vec<Value> = Vec::with_capacity(MAX_EXPR_NODES);
    work.push(EvalFrame::Eval(ast));

    while let Some(frame) = work.pop() {
        budget.consume(1)?;
        match frame {
            EvalFrame::Eval(node) => match node {
                ExprAst::Lit { value } => {
                    values.push(value.clone());
                }
                ExprAst::Ref { path } => {
                    values.push(resolve_ref_path(context, path));
                }
                ExprAst::Not { arg } => {
                    work.push(EvalFrame::ApplyUnary(UnaryOp::Not));
                    work.push(EvalFrame::Eval(arg));
                }
                ExprAst::Len { arg } => {
                    work.push(EvalFrame::ApplyUnary(UnaryOp::Len));
                    work.push(EvalFrame::Eval(arg));
                }
                ExprAst::Eq { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Eq));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Ne { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Ne));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Lt { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Lt));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Lte { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Lte));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Gt { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Gt));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Gte { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Gte));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Add { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Add));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Sub { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Sub));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Mul { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Mul));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::Div { left, right } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::Div));
                    work.push(EvalFrame::Eval(right));
                    work.push(EvalFrame::Eval(left));
                }
                ExprAst::In { item, collection } => {
                    work.push(EvalFrame::ApplyBinary(BinaryOp::In));
                    work.push(EvalFrame::Eval(collection));
                    work.push(EvalFrame::Eval(item));
                }
                ExprAst::If {
                    cond,
                    then_branch,
                    else_branch,
                } => {
                    work.push(EvalFrame::IfBranch {
                        then_branch,
                        else_branch,
                    });
                    work.push(EvalFrame::Eval(cond));
                }
                ExprAst::And { args } => {
                    if let Some((first, rest)) = args.split_first() {
                        work.push(EvalFrame::AndRest(rest));
                        work.push(EvalFrame::Eval(first));
                    } else {
                        values.push(Value::Bool(false));
                    }
                }
                ExprAst::Or { args } => {
                    if let Some((first, rest)) = args.split_first() {
                        work.push(EvalFrame::OrRest(rest));
                        work.push(EvalFrame::Eval(first));
                    } else {
                        values.push(Value::Bool(false));
                    }
                }
                ExprAst::Coalesce { args } => {
                    if let Some((first, rest)) = args.split_first() {
                        work.push(EvalFrame::CoalesceRest(rest));
                        work.push(EvalFrame::Eval(first));
                    } else {
                        values.push(Value::Null);
                    }
                }
                ExprAst::Concat { args } => {
                    work.push(EvalFrame::ApplyConcat(args.len()));
                    for child in args.iter().rev() {
                        work.push(EvalFrame::Eval(child));
                    }
                }
                ExprAst::Format { template, args } => {
                    work.push(EvalFrame::ApplyFormat {
                        template,
                        argc: args.len(),
                    });
                    for child in args.iter().rev() {
                        work.push(EvalFrame::Eval(child));
                    }
                }
            },
            EvalFrame::ApplyUnary(op) => {
                let v = values.pop().unwrap_or(Value::Null);
                match op {
                    UnaryOp::Not => values.push(Value::Bool(!is_truthy(&v))),
                    UnaryOp::Len => {
                        let out = match v {
                            Value::String(s) => Value::Number(Number::from(s.chars().count())),
                            Value::Array(a) => {
                                if a.len() > MAX_COLLECTION_ITEMS {
                                    return Err(ExprError::CollectionLimitExceeded {
                                        items: a.len(),
                                        max: MAX_COLLECTION_ITEMS,
                                    });
                                }
                                Value::Number(Number::from(a.len()))
                            }
                            Value::Object(m) => {
                                if m.len() > MAX_COLLECTION_ITEMS {
                                    return Err(ExprError::CollectionLimitExceeded {
                                        items: m.len(),
                                        max: MAX_COLLECTION_ITEMS,
                                    });
                                }
                                Value::Number(Number::from(m.len()))
                            }
                            _ => Value::Null,
                        };
                        values.push(out);
                    }
                }
            }
            EvalFrame::ApplyBinary(op) => {
                let rhs = values.pop().unwrap_or(Value::Null);
                let lhs = values.pop().unwrap_or(Value::Null);
                let out = match op {
                    BinaryOp::Eq => Value::Bool(values_equal(&lhs, &rhs)),
                    BinaryOp::Ne => Value::Bool(!values_equal(&lhs, &rhs)),
                    BinaryOp::Lt => {
                        Value::Bool(compare_ordered(&lhs, &rhs) == Some(std::cmp::Ordering::Less))
                    }
                    BinaryOp::Lte => Value::Bool(matches!(
                        compare_ordered(&lhs, &rhs),
                        Some(std::cmp::Ordering::Less | std::cmp::Ordering::Equal)
                    )),
                    BinaryOp::Gt => Value::Bool(
                        compare_ordered(&lhs, &rhs) == Some(std::cmp::Ordering::Greater),
                    ),
                    BinaryOp::Gte => Value::Bool(matches!(
                        compare_ordered(&lhs, &rhs),
                        Some(std::cmp::Ordering::Greater | std::cmp::Ordering::Equal)
                    )),
                    BinaryOp::Add => match (as_finite_f64(&lhs), as_finite_f64(&rhs)) {
                        (Some(a), Some(b)) => number_from_finite_f64(a + b),
                        _ => Value::Null,
                    },
                    BinaryOp::Sub => match (as_finite_f64(&lhs), as_finite_f64(&rhs)) {
                        (Some(a), Some(b)) => number_from_finite_f64(a - b),
                        _ => Value::Null,
                    },
                    BinaryOp::Mul => match (as_finite_f64(&lhs), as_finite_f64(&rhs)) {
                        (Some(a), Some(b)) => number_from_finite_f64(a * b),
                        _ => Value::Null,
                    },
                    BinaryOp::Div => match (as_finite_f64(&lhs), as_finite_f64(&rhs)) {
                        (Some(a), Some(b)) if b != 0.0 => number_from_finite_f64(a / b),
                        _ => Value::Null,
                    },
                    BinaryOp::In => match &rhs {
                        Value::Array(arr) => {
                            if arr.len() > MAX_COLLECTION_ITEMS {
                                return Err(ExprError::CollectionLimitExceeded {
                                    items: arr.len(),
                                    max: MAX_COLLECTION_ITEMS,
                                });
                            }
                            Value::Bool(arr.iter().any(|elem| values_equal(&lhs, elem)))
                        }
                        Value::String(haystack) => match lhs.as_str() {
                            Some(needle) => Value::Bool(haystack.contains(needle)),
                            None => Value::Bool(false),
                        },
                        Value::Object(map) => {
                            if map.len() > MAX_COLLECTION_ITEMS {
                                return Err(ExprError::CollectionLimitExceeded {
                                    items: map.len(),
                                    max: MAX_COLLECTION_ITEMS,
                                });
                            }
                            match lhs.as_str() {
                                Some(key) => Value::Bool(map.contains_key(key)),
                                None => Value::Bool(false),
                            }
                        }
                        _ => Value::Bool(false),
                    },
                };
                values.push(out);
            }
            EvalFrame::IfBranch {
                then_branch,
                else_branch,
            } => {
                let cond_val = values.pop().unwrap_or(Value::Null);
                if is_truthy(&cond_val) {
                    work.push(EvalFrame::Eval(then_branch));
                } else {
                    work.push(EvalFrame::Eval(else_branch));
                }
            }
            EvalFrame::AndRest(rest) => {
                let cur = values.pop().unwrap_or(Value::Null);
                if !is_truthy(&cur) {
                    values.push(Value::Bool(false));
                } else if let Some((next, tail)) = rest.split_first() {
                    work.push(EvalFrame::AndRest(tail));
                    work.push(EvalFrame::Eval(next));
                } else {
                    values.push(Value::Bool(true));
                }
            }
            EvalFrame::OrRest(rest) => {
                let cur = values.pop().unwrap_or(Value::Null);
                if is_truthy(&cur) {
                    values.push(Value::Bool(true));
                } else if let Some((next, tail)) = rest.split_first() {
                    work.push(EvalFrame::OrRest(tail));
                    work.push(EvalFrame::Eval(next));
                } else {
                    values.push(Value::Bool(false));
                }
            }
            EvalFrame::CoalesceRest(rest) => {
                let cur = values.pop().unwrap_or(Value::Null);
                if !cur.is_null() {
                    values.push(cur);
                } else if let Some((next, tail)) = rest.split_first() {
                    work.push(EvalFrame::CoalesceRest(tail));
                    work.push(EvalFrame::Eval(next));
                } else {
                    values.push(Value::Null);
                }
            }
            EvalFrame::ApplyConcat(argc) => {
                let split_at = values.len().saturating_sub(argc);
                let popped: Vec<Value> = values.drain(split_at..).collect();
                let mut out = String::new();
                for v in &popped {
                    let piece = value_to_plain_text(v);
                    push_bounded(&mut out, &piece)?;
                }
                values.push(Value::String(out));
            }
            EvalFrame::ApplyFormat { template, argc } => {
                let split_at = values.len().saturating_sub(argc);
                let popped: Vec<Value> = values.drain(split_at..).collect();
                let out = format_bounded(template, &popped)?;
                values.push(Value::String(out));
            }
        }
    }

    Ok(values.pop().unwrap_or(Value::Null))
}
