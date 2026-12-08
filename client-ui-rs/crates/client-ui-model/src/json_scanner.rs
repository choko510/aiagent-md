use crate::types::{MAX_SNAPSHOT_BYTES_UTF8, RejectCode};
use serde_json::{Map, Number, Value};
use std::collections::HashSet;

#[derive(Debug, Clone)]
pub struct StrictParseError {
    pub code: RejectCode,
    pub message: String,
}

impl StrictParseError {
    fn new(code: RejectCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

const MAX_JSON_DEPTH: usize = 64;

/// Enforce pre-parse 256 KiB UTF-8 cap, duplicate key rejection (including `\uXXXX` escapes),
/// and non-finite/overflow number rejection BEFORE producing a `serde_json::Value`.
pub fn parse_strict_json_object_bytes(
    raw_bytes: &[u8],
) -> Result<Map<String, Value>, StrictParseError> {
    if raw_bytes.len() > MAX_SNAPSHOT_BYTES_UTF8 {
        return Err(StrictParseError::new(
            RejectCode::PAYLOAD_TOO_LARGE,
            format!(
                "payload size {} exceeds {} bytes",
                raw_bytes.len(),
                MAX_SNAPSHOT_BYTES_UTF8
            ),
        ));
    }
    let text = std::str::from_utf8(raw_bytes).map_err(|e| {
        StrictParseError::new(RejectCode::INVALID_JSON, format!("invalid UTF-8: {e}"))
    })?;

    let mut scanner = JsonScanner {
        bytes: text.as_bytes(),
        pos: 0,
    };
    let root = scanner.parse_value(0)?;
    scanner.skip_ws();
    if scanner.pos != scanner.bytes.len() {
        return Err(StrictParseError::new(
            RejectCode::INVALID_JSON,
            "trailing characters after JSON root",
        ));
    }
    match root {
        Value::Object(map) => Ok(map),
        _ => Err(StrictParseError::new(
            RejectCode::INVALID_JSON,
            "top-level JSON value must be an object",
        )),
    }
}

pub fn parse_strict_json_object_str(raw: &str) -> Result<Map<String, Value>, StrictParseError> {
    parse_strict_json_object_bytes(raw.as_bytes())
}

struct JsonScanner<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonScanner<'a> {
    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b' ' | b'\t' | b'\n' | b'\r' => self.pos += 1,
                _ => break,
            }
        }
    }

    fn starts_with(&self, s: &[u8]) -> bool {
        self.bytes[self.pos..].starts_with(s)
    }

    fn parse_hex4(&mut self) -> Result<u16, StrictParseError> {
        if self.pos + 4 > self.bytes.len() {
            return Err(StrictParseError::new(
                RejectCode::INVALID_JSON,
                "truncated \\uXXXX escape",
            ));
        }
        let mut val: u16 = 0;
        for &b in &self.bytes[self.pos..self.pos + 4] {
            let digit = match b {
                b'0'..=b'9' => (b - b'0') as u16,
                b'a'..=b'f' => (b - b'a' + 10) as u16,
                b'A'..=b'F' => (b - b'A' + 10) as u16,
                _ => {
                    return Err(StrictParseError::new(
                        RejectCode::INVALID_JSON,
                        "invalid hex digit in \\uXXXX escape",
                    ));
                }
            };
            val = (val << 4) | digit;
        }
        self.pos += 4;
        Ok(val)
    }

    fn parse_string(&mut self) -> Result<String, StrictParseError> {
        if self.pos >= self.bytes.len() || self.bytes[self.pos] != b'"' {
            return Err(StrictParseError::new(
                RejectCode::INVALID_JSON,
                "expected JSON string",
            ));
        }
        self.pos += 1;
        let mut out = String::new();
        let mut chunk_start = self.pos;

        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b < 0x20 {
                return Err(StrictParseError::new(
                    RejectCode::INVALID_JSON,
                    "unescaped control character in JSON string",
                ));
            }
            if b == b'"' {
                if chunk_start < self.pos {
                    let slice =
                        std::str::from_utf8(&self.bytes[chunk_start..self.pos]).map_err(|_| {
                            StrictParseError::new(
                                RejectCode::INVALID_JSON,
                                "invalid UTF-8 in string",
                            )
                        })?;
                    out.push_str(slice);
                }
                self.pos += 1;
                return Ok(out);
            }
            if b == b'\\' {
                if chunk_start < self.pos {
                    let slice =
                        std::str::from_utf8(&self.bytes[chunk_start..self.pos]).map_err(|_| {
                            StrictParseError::new(
                                RejectCode::INVALID_JSON,
                                "invalid UTF-8 in string",
                            )
                        })?;
                    out.push_str(slice);
                }
                self.pos += 1;
                if self.pos >= self.bytes.len() {
                    return Err(StrictParseError::new(
                        RejectCode::INVALID_JSON,
                        "unterminated JSON escape",
                    ));
                }
                let esc = self.bytes[self.pos];
                self.pos += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\x08'),
                    b'f' => out.push('\x0C'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        let code = self.parse_hex4()?;
                        if (0xD800..=0xDBFF).contains(&code) {
                            if !self.starts_with(b"\\u") {
                                return Err(StrictParseError::new(
                                    RejectCode::INVALID_JSON,
                                    "unpaired high surrogate in JSON string",
                                ));
                            }
                            self.pos += 2;
                            let low = self.parse_hex4()?;
                            if !(0xDC00..=0xDFFF).contains(&low) {
                                return Err(StrictParseError::new(
                                    RejectCode::INVALID_JSON,
                                    "invalid low surrogate in JSON string",
                                ));
                            }
                            let combined = 0x10000
                                + (((u32::from(code) - 0xD800) << 10) | (u32::from(low) - 0xDC00));
                            let ch = char::from_u32(combined).ok_or_else(|| {
                                StrictParseError::new(
                                    RejectCode::INVALID_JSON,
                                    "invalid Unicode surrogate pair",
                                )
                            })?;
                            out.push(ch);
                        } else if (0xDC00..=0xDFFF).contains(&code) {
                            return Err(StrictParseError::new(
                                RejectCode::INVALID_JSON,
                                "lone low surrogate in JSON string",
                            ));
                        } else {
                            let ch = char::from_u32(u32::from(code)).ok_or_else(|| {
                                StrictParseError::new(
                                    RejectCode::INVALID_JSON,
                                    "invalid Unicode scalar value",
                                )
                            })?;
                            out.push(ch);
                        }
                    }
                    _ => {
                        return Err(StrictParseError::new(
                            RejectCode::INVALID_JSON,
                            "invalid JSON string escape",
                        ));
                    }
                }
                chunk_start = self.pos;
                continue;
            }
            self.pos += 1;
        }

        Err(StrictParseError::new(
            RejectCode::INVALID_JSON,
            "unterminated JSON string",
        ))
    }

    fn parse_number(&mut self) -> Result<Value, StrictParseError> {
        let start = self.pos;
        if self.bytes[self.pos] == b'-' {
            self.pos += 1;
            if self.pos >= self.bytes.len() {
                return Err(StrictParseError::new(
                    RejectCode::INVALID_JSON,
                    "unexpected '-' in JSON number",
                ));
            }
        }
        if self.bytes[self.pos] == b'0' {
            self.pos += 1;
            if self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                return Err(StrictParseError::new(
                    RejectCode::INVALID_JSON,
                    "leading zero not allowed in JSON number",
                ));
            }
        } else if self.bytes[self.pos].is_ascii_digit() {
            while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                self.pos += 1;
            }
        } else {
            return Err(StrictParseError::new(
                RejectCode::INVALID_JSON,
                "invalid JSON number",
            ));
        }

        let mut is_float = false;
        if self.pos < self.bytes.len() && self.bytes[self.pos] == b'.' {
            is_float = true;
            self.pos += 1;
            if self.pos >= self.bytes.len() || !self.bytes[self.pos].is_ascii_digit() {
                return Err(StrictParseError::new(
                    RejectCode::INVALID_JSON,
                    "expected fractional digits in JSON number",
                ));
            }
            while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                self.pos += 1;
            }
        }

        if self.pos < self.bytes.len()
            && (self.bytes[self.pos] == b'e' || self.bytes[self.pos] == b'E')
        {
            is_float = true;
            self.pos += 1;
            if self.pos < self.bytes.len()
                && (self.bytes[self.pos] == b'+' || self.bytes[self.pos] == b'-')
            {
                self.pos += 1;
            }
            if self.pos >= self.bytes.len() || !self.bytes[self.pos].is_ascii_digit() {
                return Err(StrictParseError::new(
                    RejectCode::INVALID_JSON,
                    "expected exponent digits in JSON number",
                ));
            }
            while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                self.pos += 1;
            }
        }

        let lexeme = std::str::from_utf8(&self.bytes[start..self.pos]).map_err(|_| {
            StrictParseError::new(RejectCode::INVALID_JSON, "invalid UTF-8 in number")
        })?;

        if !is_float {
            if let Ok(i) = lexeme.parse::<i64>() {
                return Ok(Value::Number(Number::from(i)));
            }
            if !lexeme.starts_with('-')
                && let Ok(u) = lexeme.parse::<u64>()
            {
                return Ok(Value::Number(Number::from(u)));
            }
        }

        let f = lexeme.parse::<f64>().map_err(|_| {
            StrictParseError::new(
                RejectCode::NON_FINITE_NUMBER,
                format!("non-finite float overflow: {lexeme}"),
            )
        })?;
        if !f.is_finite() {
            return Err(StrictParseError::new(
                RejectCode::NON_FINITE_NUMBER,
                format!("non-finite float overflow: {lexeme}"),
            ));
        }
        let num = Number::from_f64(f).ok_or_else(|| {
            StrictParseError::new(
                RejectCode::NON_FINITE_NUMBER,
                format!("non-finite float overflow: {lexeme}"),
            )
        })?;
        Ok(Value::Number(num))
    }

    fn parse_value(&mut self, depth: usize) -> Result<Value, StrictParseError> {
        if depth > MAX_JSON_DEPTH {
            return Err(StrictParseError::new(
                RejectCode::INVALID_JSON,
                "JSON nesting depth exceeded",
            ));
        }
        self.skip_ws();
        if self.pos >= self.bytes.len() {
            return Err(StrictParseError::new(
                RejectCode::INVALID_JSON,
                "unexpected end of JSON",
            ));
        }

        match self.bytes[self.pos] {
            b'{' => {
                self.pos += 1;
                let mut map = Map::new();
                let mut seen_keys = HashSet::new();
                self.skip_ws();
                if self.pos < self.bytes.len() && self.bytes[self.pos] == b'}' {
                    self.pos += 1;
                    return Ok(Value::Object(map));
                }
                loop {
                    self.skip_ws();
                    let key = self.parse_string()?;
                    if !seen_keys.insert(key.clone()) {
                        return Err(StrictParseError::new(
                            RejectCode::DUPLICATE_JSON_KEY,
                            format!("duplicate JSON key: {key}"),
                        ));
                    }
                    self.skip_ws();
                    if self.pos >= self.bytes.len() || self.bytes[self.pos] != b':' {
                        return Err(StrictParseError::new(
                            RejectCode::INVALID_JSON,
                            "expected ':' in JSON object",
                        ));
                    }
                    self.pos += 1;
                    let val = self.parse_value(depth + 1)?;
                    map.insert(key, val);
                    self.skip_ws();
                    if self.pos >= self.bytes.len() {
                        return Err(StrictParseError::new(
                            RejectCode::INVALID_JSON,
                            "unterminated JSON object",
                        ));
                    }
                    match self.bytes[self.pos] {
                        b'}' => {
                            self.pos += 1;
                            return Ok(Value::Object(map));
                        }
                        b',' => {
                            self.pos += 1;
                        }
                        _ => {
                            return Err(StrictParseError::new(
                                RejectCode::INVALID_JSON,
                                "expected ',' or '}' in JSON object",
                            ));
                        }
                    }
                }
            }
            b'[' => {
                self.pos += 1;
                let mut arr = Vec::new();
                self.skip_ws();
                if self.pos < self.bytes.len() && self.bytes[self.pos] == b']' {
                    self.pos += 1;
                    return Ok(Value::Array(arr));
                }
                loop {
                    arr.push(self.parse_value(depth + 1)?);
                    self.skip_ws();
                    if self.pos >= self.bytes.len() {
                        return Err(StrictParseError::new(
                            RejectCode::INVALID_JSON,
                            "unterminated JSON array",
                        ));
                    }
                    match self.bytes[self.pos] {
                        b']' => {
                            self.pos += 1;
                            return Ok(Value::Array(arr));
                        }
                        b',' => {
                            self.pos += 1;
                        }
                        _ => {
                            return Err(StrictParseError::new(
                                RejectCode::INVALID_JSON,
                                "expected ',' or ']' in JSON array",
                            ));
                        }
                    }
                }
            }
            b'"' => self.parse_string().map(Value::String),
            b't' if self.starts_with(b"true") => {
                self.pos += 4;
                Ok(Value::Bool(true))
            }
            b'f' if self.starts_with(b"false") => {
                self.pos += 5;
                Ok(Value::Bool(false))
            }
            b'n' if self.starts_with(b"null") => {
                self.pos += 4;
                Ok(Value::Null)
            }
            b'N' if self.starts_with(b"NaN") => Err(StrictParseError::new(
                RejectCode::NON_FINITE_NUMBER,
                "non-finite JSON constant: NaN",
            )),
            b'I' if self.starts_with(b"Infinity") => Err(StrictParseError::new(
                RejectCode::NON_FINITE_NUMBER,
                "non-finite JSON constant: Infinity",
            )),
            b'-' if self.starts_with(b"-Infinity") => Err(StrictParseError::new(
                RejectCode::NON_FINITE_NUMBER,
                "non-finite JSON constant: -Infinity",
            )),
            b'+' if self.starts_with(b"+Infinity") => Err(StrictParseError::new(
                RejectCode::NON_FINITE_NUMBER,
                "non-finite JSON constant: +Infinity",
            )),
            b'-' | b'0'..=b'9' => self.parse_number(),
            _ => Err(StrictParseError::new(
                RejectCode::INVALID_JSON,
                format!("unexpected token at byte offset {}", self.pos),
            )),
        }
    }
}
