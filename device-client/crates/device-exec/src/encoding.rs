//! Text encoding detection and decoding (UTF-8, BOM, UTF-16LE/BE, CP932/Shift_JIS, GBK, etc.).
//!
//! Selectively adapted from `fastsh/src/encoding.rs` (commits `ed05f34362725afe932bfbaa76f1fa270ec9512e`..`v1.4.2`),
//! stripped of `deno_task_shell` pipe adapters, CLI `iconv`, and ambient `FASTSH_FALLBACK_ENCODING`.

use encoding_rs::{Encoding, UTF_16BE, UTF_16LE, UTF_8};

/// Explicit or automatic encoding mode for decoding file contents or process output.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum EncodingMode {
    /// UTF-8 fast path with UTF-8/UTF-16 BOM sniffing and optional platform codepage fallback.
    #[default]
    Auto,
    /// Strict UTF-8 lossy decode without BOM sniffing or codepage fallback.
    None,
    /// Force decoding with a specific `encoding_rs` encoding.
    Explicit(&'static Encoding),
}

impl EncodingMode {
    pub fn bom_sniffing(self) -> bool {
        matches!(self, Self::Auto) || matches!(self, Self::Explicit(enc) if enc == UTF_8)
    }
}

/// Resolves an encoding label (WHATWG labels plus common Windows codepage aliases like `cp932`).
pub fn resolve_encoding_mode(label: &str) -> Result<EncodingMode, String> {
    let trimmed = label.trim();
    if trimmed.is_empty() {
        return Ok(EncodingMode::Auto);
    }
    let norm = trimmed.to_ascii_lowercase();
    if norm == "auto" {
        return Ok(EncodingMode::Auto);
    }
    if norm == "none" {
        return Ok(EncodingMode::None);
    }
    let mapped = match norm.as_str() {
        "cp932" | "ms932" | "windows-31j" | "sjis" | "shift_jis" | "shift-jis" => {
            Some(encoding_rs::SHIFT_JIS)
        }
        "cp936" | "ms936" | "gbk" | "gb2312" => Some(encoding_rs::GBK),
        "gb18030" => Some(encoding_rs::GB18030),
        "cp949" | "ms949" | "euc-kr" | "euckr" => Some(encoding_rs::EUC_KR),
        "cp950" | "ms950" | "big5" => Some(encoding_rs::BIG5),
        "euc-jp" | "eucjp" => Some(encoding_rs::EUC_JP),
        "cp1252" | "latin1" | "iso-8859-1" => Some(encoding_rs::WINDOWS_1252),
        "utf8" | "utf-8" => Some(UTF_8),
        "utf16le" | "utf-16le" => Some(UTF_16LE),
        "utf16be" | "utf-16be" => Some(UTF_16BE),
        other => Encoding::for_label_no_replacement(other.as_bytes()),
    };
    mapped
        .map(EncodingMode::Explicit)
        .ok_or_else(|| format!("UNSUPPORTED_ENCODING: {label}"))
}

#[cfg(windows)]
#[link(name = "kernel32")]
extern "system" {
    fn GetConsoleOutputCP() -> u32;
    fn GetOEMCP() -> u32;
    fn GetACP() -> u32;
}

/// Maps a Windows code page identifier to its corresponding `encoding_rs` encoding.
pub fn windows_codepage_to_encoding(cp: u32) -> Option<&'static Encoding> {
    match cp {
        866 => Some(encoding_rs::IBM866),
        874 => Some(encoding_rs::WINDOWS_874),
        932 => Some(encoding_rs::SHIFT_JIS),
        936 => Some(encoding_rs::GBK),
        949 => Some(encoding_rs::EUC_KR),
        950 => Some(encoding_rs::BIG5),
        1250 => Some(encoding_rs::WINDOWS_1250),
        1251 => Some(encoding_rs::WINDOWS_1251),
        1252 => Some(encoding_rs::WINDOWS_1252),
        1253 => Some(encoding_rs::WINDOWS_1253),
        1254 => Some(encoding_rs::WINDOWS_1254),
        1255 => Some(encoding_rs::WINDOWS_1255),
        1256 => Some(encoding_rs::WINDOWS_1256),
        1257 => Some(encoding_rs::WINDOWS_1257),
        1258 => Some(encoding_rs::WINDOWS_1258),
        54936 => Some(encoding_rs::GB18030),
        _ => None,
    }
}

/// Picks an automatic Windows fallback encoding from `(GetConsoleOutputCP, GetOEMCP, GetACP)`.
pub fn detect_windows_codepage_encoding(
    console_cp: u32,
    oem_cp: u32,
    acp: u32,
) -> Option<&'static Encoding> {
    if console_cp != 0 && console_cp != 65001 {
        if let Some(enc) = windows_codepage_to_encoding(console_cp) {
            return Some(enc);
        }
    }
    if oem_cp != 0 && oem_cp != 65001 {
        if let Some(enc) = windows_codepage_to_encoding(oem_cp) {
            return Some(enc);
        }
    }
    if matches!(acp, 932 | 936 | 949 | 950 | 54936) {
        return windows_codepage_to_encoding(acp);
    }
    None
}

/// Returns the active Windows console/OEM/CJK-ACP fallback encoding, if any.
pub fn system_console_encoding() -> Option<&'static Encoding> {
    #[cfg(windows)]
    {
        let (console_cp, oem_cp, acp) = unsafe { (GetConsoleOutputCP(), GetOEMCP(), GetACP()) };
        detect_windows_codepage_encoding(console_cp, oem_cp, acp)
    }
    #[cfg(not(windows))]
    {
        None
    }
}

/// Result of decoding raw bytes into UTF-8 text.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DecodedText {
    pub text: String,
    pub encoding_used: &'static str,
    pub invalid_sequences: usize,
    pub had_bom: bool,
}

fn decode_utf8_lossy_counted(bytes: &[u8]) -> (String, usize) {
    let mut out = String::with_capacity(bytes.len());
    let mut invalid_sequences = 0usize;
    let mut cursor = bytes;
    loop {
        match std::str::from_utf8(cursor) {
            Ok(valid) => {
                out.push_str(valid);
                break;
            }
            Err(err) => {
                let (valid, after_valid) = cursor.split_at(err.valid_up_to());
                out.push_str(
                    std::str::from_utf8(valid).expect("valid_up_to is always valid UTF-8"),
                );
                out.push('\u{FFFD}');
                invalid_sequences += 1;
                let skip = err.error_len().unwrap_or(after_valid.len());
                cursor = &after_valid[skip..];
            }
        }
    }
    (out, invalid_sequences)
}

/// Decodes raw bytes according to `mode` and optional fallback encoding (e.g. `SHIFT_JIS` for CP932).
pub fn decode_bytes(
    bytes: &[u8],
    mode: EncodingMode,
    fallback: Option<&'static Encoding>,
) -> DecodedText {
    if bytes.is_empty() {
        return DecodedText {
            text: String::new(),
            encoding_used: "utf-8",
            invalid_sequences: 0,
            had_bom: false,
        };
    }

    match mode {
        EncodingMode::None => {
            let (text, invalid_sequences) = decode_utf8_lossy_counted(bytes);
            DecodedText {
                text,
                encoding_used: "utf-8",
                invalid_sequences,
                had_bom: false,
            }
        }
        EncodingMode::Explicit(enc) => {
            if enc == UTF_8 {
                let (slice, had_bom) = match bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]) {
                    Some(rest) => (rest, true),
                    None => (bytes, false),
                };
                let (text, invalid_sequences) = decode_utf8_lossy_counted(slice);
                DecodedText {
                    text,
                    encoding_used: "utf-8",
                    invalid_sequences,
                    had_bom,
                }
            } else {
                let (cow, had_errors) = enc.decode_without_bom_handling(bytes);
                DecodedText {
                    text: cow.into_owned(),
                    encoding_used: enc.name(),
                    invalid_sequences: usize::from(had_errors),
                    had_bom: false,
                }
            }
        }
        EncodingMode::Auto => {
            // BOM sniffing first (UTF-8, UTF-16LE, UTF-16BE).
            if let Some((enc, bom_len)) = Encoding::for_bom(bytes) {
                let slice = &bytes[bom_len..];
                if enc == UTF_8 {
                    let (text, invalid_sequences) = decode_utf8_lossy_counted(slice);
                    return DecodedText {
                        text,
                        encoding_used: "utf-8",
                        invalid_sequences,
                        had_bom: true,
                    };
                }
                let (cow, had_errors) = enc.decode_without_bom_handling(slice);
                return DecodedText {
                    text: cow.into_owned(),
                    encoding_used: enc.name(),
                    invalid_sequences: usize::from(had_errors),
                    had_bom: true,
                };
            }

            // Fast path: valid UTF-8.
            if let Ok(valid) = std::str::from_utf8(bytes) {
                return DecodedText {
                    text: valid.to_owned(),
                    encoding_used: "utf-8",
                    invalid_sequences: 0,
                    had_bom: false,
                };
            }

            // Fallback encoding if explicitly provided or detected from Windows console codepage.
            let eff_fallback = fallback.or_else(system_console_encoding);
            if let Some(enc) = eff_fallback {
                let (cow, had_errors) = enc.decode_without_bom_handling(bytes);
                if !had_errors {
                    return DecodedText {
                        text: cow.into_owned(),
                        encoding_used: enc.name(),
                        invalid_sequences: 0,
                        had_bom: false,
                    };
                }
            }

            let (text, invalid_sequences) = decode_utf8_lossy_counted(bytes);
            DecodedText {
                text,
                encoding_used: "utf-8",
                invalid_sequences,
                had_bom: false,
            }
        }
    }
}

/// Trims an incomplete trailing UTF-8 sequence (1-3 bytes) produced when a valid UTF-8
/// byte stream is truncated at a fixed byte ceiling.
///
/// Leaving a split multi-byte codepoint at the end causes [`decode_bytes`] in
/// [`EncodingMode::Auto`] to miss the UTF-8 fast path and fall back to a legacy codepage
/// (e.g. CP932/Shift_JIS), producing mojibake across the buffer.
///
/// Only trims when every preceding byte is valid UTF-8 (`err.error_len().is_none()`), so
/// non-UTF-8 / legacy-encoded buffers and binary buffers remain untouched.
pub fn trim_truncated_utf8_tail(buf: &mut Vec<u8>) {
    if let Err(err) = std::str::from_utf8(buf) {
        if err.error_len().is_none() {
            buf.truncate(err.valid_up_to());
        }
    }
}

/// Checks whether a byte sample looks binary (contains NUL byte, excluding UTF-16 BOM).
#[inline]
pub fn is_binary_sample(sample: &[u8]) -> bool {
    if sample.starts_with(b"\xFF\xFE") || sample.starts_with(b"\xFE\xFF") {
        return false;
    }
    memchr::memchr(0, sample).is_some()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_cp932_and_utf16_aliases() {
        assert_eq!(
            resolve_encoding_mode("cp932").unwrap(),
            EncodingMode::Explicit(encoding_rs::SHIFT_JIS)
        );
        assert_eq!(
            resolve_encoding_mode("UTF-16LE").unwrap(),
            EncodingMode::Explicit(UTF_16LE)
        );
        assert!(resolve_encoding_mode("nonexistent-enc").is_err());
    }

    #[test]
    fn decodes_cp932_and_utf16_bom_and_utf8() {
        // "テスト" in Shift_JIS / CP932
        let cp932 = [0x83, 0x65, 0x83, 0x58, 0x83, 0x67];
        let dec = decode_bytes(&cp932, EncodingMode::Auto, Some(encoding_rs::SHIFT_JIS));
        assert_eq!(dec.text, "テスト");
        assert_eq!(dec.encoding_used, "Shift_JIS");
        assert_eq!(dec.invalid_sequences, 0);

        // UTF-16LE with BOM: "あ" (U+3042)
        let utf16le = [0xFF, 0xFE, 0x42, 0x30];
        let dec16 = decode_bytes(&utf16le, EncodingMode::Auto, None);
        assert_eq!(dec16.text, "あ");
        assert!(dec16.had_bom);
        assert!(!is_binary_sample(&utf16le));
        assert!(is_binary_sample(b"abc\0def"));
    }

    #[test]
    fn detects_windows_codepages() {
        assert_eq!(
            detect_windows_codepage_encoding(932, 932, 932),
            Some(encoding_rs::SHIFT_JIS)
        );
        assert_eq!(
            detect_windows_codepage_encoding(0, 65001, 936),
            Some(encoding_rs::GBK)
        );
        assert_eq!(detect_windows_codepage_encoding(65001, 65001, 1252), None);
    }
    #[test]
    fn trims_incomplete_utf8_tail_without_touching_legacy_bytes() {
        // "a日" is [b'a', 0xE6, 0x97, 0xA5]; truncating at 3 bytes leaves incomplete 2-byte tail.
        let mut cut = "a日".as_bytes()[..3].to_vec();
        trim_truncated_utf8_tail(&mut cut);
        assert_eq!(cut, b"a");
        let dec = decode_bytes(&cut, EncodingMode::Auto, Some(encoding_rs::SHIFT_JIS));
        assert_eq!(dec.text, "a");
        assert_eq!(dec.encoding_used, "utf-8");
        assert_eq!(dec.invalid_sequences, 0);

        // 4-byte emoji cut after 2 bytes: "ok😀" -> keep "ok"
        let full = "ok😀".as_bytes();
        let mut cut4 = full[..4].to_vec();
        trim_truncated_utf8_tail(&mut cut4);
        assert_eq!(cut4, b"ok");

        // Valid Shift_JIS bytes ("テスト") must not be truncated because invalid UTF-8 occurs before EOF.
        let mut sjis = vec![0x83, 0x65, 0x83, 0x58, 0x83, 0x67];
        trim_truncated_utf8_tail(&mut sjis);
        assert_eq!(sjis, vec![0x83, 0x65, 0x83, 0x58, 0x83, 0x67]);
    }
}
