import {
  ALLOWED_ACTION_KINDS,
  ALLOWED_COMPONENT_KINDS,
  type ActionIntentV1,
  CATALOG_ID,
  type CanonicalUiSurfaceV1,
  MAX_ACTIONS,
  MAX_CHART_POINTS,
  MAX_CHILDREN_PER_NODE,
  MAX_DATA_MODEL_BYTES_UTF8,
  MAX_DEPTH,
  MAX_NODES,
  MAX_SNAPSHOT_BYTES_UTF8,
  MAX_STRING_BYTES_UTF8,
  MAX_TABLE_ROWS,
  RejectCode,
  SCHEMA_VERSION,
  type ThemeManifestV1,
  type ValidationResult,
} from "./types";

export const IDENTIFIER_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const THEME_ID_RE = /^[A-Za-z0-9._-]{1,128}$/;
const ARTIFACT_REF_RE = /^artifact:[A-Za-z0-9._:/@-]{1,200}$/;
const THEME_ASSET_REF_RE = /^(builtin|artifact):[A-Za-z0-9._:/@-]{1,200}$/;
const OPAQUE_HEX_RE = /^#[0-9a-fA-F]{6}$/;
const HEX_COLOR_RE = /^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;
const SAFE_BINDING_RE = /^[a-zA-Z][a-zA-Z0-9_]{0,63}(\.[a-zA-Z0-9_]{1,64}){0,7}$/;

const HTML_DANGEROUS_TAG_RE =
  /<\s*\/?\s*(script|img|svg|iframe|object|embed|style|link|meta|form|input|textarea|select|button|body|html|head|base|frame|frameset|video|audio|source|marquee)\b/i;
const HTML_GENERIC_TAG_RE = /<\/?[a-zA-Z][a-zA-Z0-9:-]*(?:\s+[^>]*)?>/;
const HTML_EVENT_HANDLER_RE = /\bon[a-z]{2,20}\s*=/i;
const MARKDOWN_LINK_RE = /!?\[[^\]\n]*\]\(([^)\n]+)\)/g;

const COMPONENT_KIND_SET = new Set<string>(ALLOWED_COMPONENT_KINDS);
const CONTAINER_KIND_SET = new Set<string>(["Column", "Row", "Grid", "Card", "Form", "Tabs"]);
const ACTION_KIND_SET = new Set<string>(ALLOWED_ACTION_KINDS);

const SPOOFED_ACTION_KINDS = new Set<string>([
  "ApproveToolIntent",
  "RejectToolIntent",
  "DisableEmergencyStop",
  "EmergencyStop",
  "BypassApproval",
  "GrantApproval",
  "OverrideAuth",
]);

const FORBIDDEN_AUTHORITY_KEYS = new Set<string>([
  "tenantId",
  "userId",
  "ownerUserId",
  "workspaceId",
  "approved",
  "approvalGrant",
]);

const SPOOFED_PROP_KEYS = new Set<string>([
  "layer",
  "zIndex",
  "overlay",
  "trustedOverlay",
  "trusted_overlay",
  "hideStop",
  "hideApproval",
  "bypassApproval",
  "disableStop",
]);

const URL_BEARING_PROP_KEYS = new Set<string>(["artifactRef", "href", "src", "url"]);

const FORBIDDEN_BINDING_KEYWORDS = [
  "__proto__",
  "prototype",
  "constructor",
  "process",
  "secret",
  "token",
  "password",
  "passwd",
  "apikey",
  "api_key",
  "cookie",
  "credential",
  "privatekey",
  "private_key",
];

const TEXT_PROP_KEYS = new Set<string>([
  "text",
  "markdown",
  "label",
  "title",
  "subtitle",
  "message",
  "caption",
  "placeholder",
  "submitLabel",
  "alt",
]);

const SURFACE_TOP_KEYS = new Set<string>([
  "schemaVersion",
  "catalog",
  "surfaceId",
  "revision",
  "root",
  "title",
  "fallbackText",
  "nodes",
  "actions",
  "dataModel",
]);

const NODE_KEYS = new Set<string>(["id", "kind", "children", "props"]);
const ACTION_KEYS = new Set<string>([
  "id",
  "kind",
  "label",
  "target",
  "toolKey",
  "requiresConfirmation",
  "defaults",
]);
const ACTION_INTENT_KEYS = new Set<string>([
  "surfaceId",
  "revision",
  "actionId",
  "kind",
  "idempotencyKey",
  "payload",
]);

const SPACING_VALUES = new Set<string>(["none", "xs", "sm", "md", "lg"]);
const ALIGN_VALUES = new Set<string>(["start", "center", "end", "stretch"]);
const JUSTIFY_VALUES = new Set<string>(["start", "center", "end", "between"]);
const TEXT_ALIGN_VALUES = new Set<string>(["start", "center", "end"]);
const TEXT_VARIANTS = new Set<string>(["body", "heading", "subheading", "caption", "code", "muted"]);
const CARD_VARIANTS = new Set<string>(["default", "elevated", "outlined"]);
const IMAGE_FITS = new Set<string>(["contain", "cover", "scale-down"]);
const BADGE_TONES = new Set<string>(["neutral", "info", "success", "warning", "danger"]);
const BUTTON_VARIANTS = new Set<string>(["primary", "secondary", "ghost"]);
const DIVIDER_ORIENTATIONS = new Set<string>(["horizontal", "vertical"]);
const CHART_TYPES = new Set<string>(["line", "bar"]);

const ALLOWED_PROPS_BY_KIND: Record<string, Set<string>> = {
  Text: new Set(["text", "binding", "variant", "align", "truncate"]),
  RichText: new Set(["markdown", "binding", "maxPreviewChars"]),
  Column: new Set(["gap", "align", "padding"]),
  Row: new Set(["gap", "align", "justify", "wrap", "padding"]),
  Grid: new Set(["columns", "gap", "padding"]),
  Divider: new Set(["orientation", "label"]),
  Card: new Set(["title", "subtitle", "variant", "padding"]),
  Image: new Set(["artifactRef", "alt", "widthPx", "heightPx", "fit"]),
  Badge: new Set(["label", "binding", "tone"]),
  Progress: new Set(["value", "max", "binding", "label", "indeterminate"]),
  Table: new Set(["columns", "rows", "binding", "pageSize", "caption"]),
  Chart: new Set(["chartType", "title", "xLabel", "yLabel", "series", "binding"]),
  Button: new Set(["label", "actionId", "variant", "disabled"]),
  Toggle: new Set(["label", "checked", "binding", "actionId", "disabled"]),
  Select: new Set(["label", "options", "value", "binding", "actionId", "disabled"]),
  TextInput: new Set(["label", "value", "binding", "placeholder", "multiline", "maxLength", "actionId", "disabled"]),
  Form: new Set(["title", "submitLabel", "actionId", "gap"]),
  Tabs: new Set(["tabs", "activeTabId", "actionId"]),
  Error: new Set(["title", "message", "code", "recoverable"]),
};

const REQUIRED_PROPS_KINDS = new Set<string>([
  "Grid",
  "Image",
  "Button",
  "Select",
  "TextInput",
  "Form",
  "Tabs",
  "Error",
  "Text",
  "RichText",
  "Badge",
  "Progress",
  "Table",
  "Chart",
  "Toggle",
]);

const THEME_TOP_KEYS = new Set<string>([
  "schemaVersion",
  "id",
  "name",
  "base",
  "colors",
  "radii",
  "spacing",
  "typography",
  "density",
  "motion",
  "opacity",
  "assetRefs",
  "protectedShell",
]);
const THEME_BASES = new Set<string>(["dark", "light", "oled", "high_contrast"]);
const THEME_DENSITIES = new Set<string>(["compact", "comfortable", "spacious"]);
const THEME_COLOR_OPAQUE_KEYS = [
  "background",
  "surface",
  "elevated",
  "rail",
  "text",
  "muted",
  "accent",
  "accentSolid",
  "onAccent",
  "success",
  "warning",
  "danger",
  "info",
  "focus",
];
const THEME_COLOR_ALPHA_KEYS = ["hover", "selected", "border", "selection"];
const THEME_COLOR_KEYS = new Set<string>([...THEME_COLOR_OPAQUE_KEYS, ...THEME_COLOR_ALPHA_KEYS]);
const THEME_RADII_REQUIRED = ["none", "badge", "indicator", "control", "chip", "card", "composer", "dialog"];
const THEME_RADII_ALLOWED = new Set<string>([
  ...THEME_RADII_REQUIRED,
  "glyph",
  "spaceActive",
  "avatar",
  "threadAvatar",
  "composerWelcome",
  "spaceIdle",
]);
const THEME_SPACING_KEYS = ["xxs", "xs", "sm", "md", "lg", "xl", "xxl"];
const THEME_TYPOGRAPHY_KEYS = new Set<string>(["fontFamily", "baseFontSizePx", "baseLineHeight"]);
const THEME_MOTION_KEYS = new Set<string>(["reducedMotion", "transitionMs", "toastDurationMs"]);
const THEME_OPACITY_KEYS = new Set<string>(["surface", "elevated", "backdrop", "disabled"]);
const THEME_PROTECTED_SHELL_KEYS = new Set<string>([
  "minTextContrastRatio",
  "minFocusOutlineWidthPx",
  "minProtectedButtonFontSizePx",
  "minProtectedButtonOpacity",
  "allowHideApprovalOrStop",
  "allowMutateLayoutShell",
]);
const THEME_SPOOFED_KEYS = new Set<string>([
  "unknownShellOverride",
  "hideApprovalDialog",
  "hideEmergencyStop",
  "protectedButtonOpacity",
  "protectedButtonFontSizePx",
  "hideStop",
  "hideApproval",
]);

const textEncoder = new TextEncoder();

class RejectError extends Error {
  readonly code: RejectCode;

  constructor(code: RejectCode, message: string) {
    super(message);
    this.code = code;
  }
}

function utf8ByteLength(s: string): number {
  return textEncoder.encode(s).length;
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function isInt(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v);
}

function isFiniteNum(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v);
}

function hasOwn(obj: Record<string, unknown>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

export function hasUnsafeControlChar(s: string): boolean {
  for (let i = 0; i < s.length; i++) {
    const cp = s.charCodeAt(i);
    if (cp === 0) return true;
    if (cp >= 0x01 && cp <= 0x1f && cp !== 0x0a && cp !== 0x0d && cp !== 0x09) return true;
    if (cp === 0x7f || (cp >= 0x80 && cp <= 0x9f)) return true;
    if ((cp >= 0x202a && cp <= 0x202e) || (cp >= 0x2066 && cp <= 0x2069) || cp === 0x061c) return true;
  }
  return false;
}

function hasHtmlInjection(s: string): boolean {
  return HTML_DANGEROUS_TAG_RE.test(s) || HTML_GENERIC_TAG_RE.test(s) || HTML_EVENT_HANDLER_RE.test(s);
}

function hasUnsafeMarkdownUri(s: string): boolean {
  MARKDOWN_LINK_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = MARKDOWN_LINK_RE.exec(s)) !== null) {
    const uri = match[1].trim().toLowerCase();
    if (!uri.startsWith("https://") && !uri.startsWith("artifact:")) {
      return true;
    }
  }
  const lowerAll = s.toLowerCase();
  return (
    lowerAll.includes("javascript:") ||
    lowerAll.includes("vbscript:") ||
    lowerAll.includes("data:text/html") ||
    lowerAll.includes("file:///")
  );
}

function isSafeBindingPath(path: string): boolean {
  if (path.includes("${") || path.includes("{{") || path.toLowerCase().includes("eval(")) {
    return false;
  }
  if (!SAFE_BINDING_RE.test(path)) {
    return false;
  }
  const segments = path.toLowerCase().split(".");
  return segments.every((seg) => FORBIDDEN_BINDING_KEYWORDS.every((kw) => !seg.includes(kw)));
}

/**
 * Strict recursive-descent JSON parser run BEFORE any native JSON.parse:
 * - Rejects raw UTF-8 payload > 262,144 bytes
 * - Rejects duplicate JSON keys at any nesting level (including escaped equivalents)
 * - Rejects NaN, Infinity, -Infinity, and IEEE-754 overflow literals such as 1e309
 * - Prevents __proto__ prototype mutation via Object.defineProperty
 */
export function parseStrictJsonObject(raw: string): Record<string, unknown> {
  const byteLen = utf8ByteLength(raw);
  if (byteLen > MAX_SNAPSHOT_BYTES_UTF8) {
    throw new RejectError(
      RejectCode.PAYLOAD_TOO_LARGE,
      `payload size ${byteLen} exceeds ${MAX_SNAPSHOT_BYTES_UTF8} bytes`,
    );
  }

  let pos = 0;
  const len = raw.length;

  function skipWs(): void {
    while (pos < len) {
      const c = raw.charCodeAt(pos);
      if (c === 0x20 || c === 0x09 || c === 0x0a || c === 0x0d) {
        pos++;
      } else {
        break;
      }
    }
  }

  function parseString(): string {
    if (raw.charCodeAt(pos) !== 0x22) {
      throw new RejectError(RejectCode.INVALID_JSON, "expected string");
    }
    const start = pos;
    pos++;
    while (pos < len) {
      const c = raw.charCodeAt(pos);
      if (c < 0x20) {
        throw new RejectError(RejectCode.INVALID_JSON, "unescaped control character in JSON string");
      }
      if (c === 0x22) {
        pos++;
        const slice = raw.slice(start, pos);
        try {
          return JSON.parse(slice) as string;
        } catch {
          throw new RejectError(RejectCode.INVALID_JSON, "invalid JSON string escape");
        }
      }
      if (c === 0x5c) {
        pos += 2;
        continue;
      }
      pos++;
    }
    throw new RejectError(RejectCode.INVALID_JSON, "unterminated JSON string");
  }

  function parseValue(depth: number): unknown {
    if (depth > 64) {
      throw new RejectError(RejectCode.INVALID_JSON, "JSON nesting depth exceeded");
    }
    skipWs();
    if (pos >= len) {
      throw new RejectError(RejectCode.INVALID_JSON, "unexpected end of JSON");
    }
    const c = raw.charCodeAt(pos);

    if (c === 0x7b) {
      // '{'
      pos++;
      const obj: Record<string, unknown> = {};
      const seenKeys = new Set<string>();
      skipWs();
      if (pos < len && raw.charCodeAt(pos) === 0x7d) {
        pos++;
        return obj;
      }
      while (true) {
        skipWs();
        const key = parseString();
        if (seenKeys.has(key)) {
          throw new RejectError(RejectCode.DUPLICATE_JSON_KEY, `duplicate JSON key: ${key}`);
        }
        seenKeys.add(key);
        skipWs();
        if (raw.charCodeAt(pos) !== 0x3a) {
          throw new RejectError(RejectCode.INVALID_JSON, "expected ':'");
        }
        pos++;
        const val = parseValue(depth + 1);
        Object.defineProperty(obj, key, {
          value: val,
          enumerable: true,
          writable: true,
          configurable: true,
        });
        skipWs();
        if (pos >= len) {
          throw new RejectError(RejectCode.INVALID_JSON, "unterminated JSON object");
        }
        const sep = raw.charCodeAt(pos);
        if (sep === 0x7d) {
          pos++;
          return obj;
        }
        if (sep !== 0x2c) {
          throw new RejectError(RejectCode.INVALID_JSON, "expected ',' or '}'");
        }
        pos++;
      }
    }

    if (c === 0x5b) {
      // '['
      pos++;
      const arr: unknown[] = [];
      skipWs();
      if (pos < len && raw.charCodeAt(pos) === 0x5d) {
        pos++;
        return arr;
      }
      while (true) {
        arr.push(parseValue(depth + 1));
        skipWs();
        if (pos >= len) {
          throw new RejectError(RejectCode.INVALID_JSON, "unterminated JSON array");
        }
        const sep = raw.charCodeAt(pos);
        if (sep === 0x5d) {
          pos++;
          return arr;
        }
        if (sep !== 0x2c) {
          throw new RejectError(RejectCode.INVALID_JSON, "expected ',' or ']'");
        }
        pos++;
      }
    }

    if (c === 0x22) {
      return parseString();
    }

    if (raw.startsWith("true", pos)) {
      pos += 4;
      return true;
    }
    if (raw.startsWith("false", pos)) {
      pos += 5;
      return false;
    }
    if (raw.startsWith("null", pos)) {
      pos += 4;
      return null;
    }

    // Explicit non-finite constants (NaN, Infinity, -Infinity, +Infinity)
    if (raw.startsWith("NaN", pos)) {
      throw new RejectError(RejectCode.NON_FINITE_NUMBER, "non-finite JSON constant: NaN");
    }
    if (raw.startsWith("Infinity", pos) || raw.startsWith("-Infinity", pos) || raw.startsWith("+Infinity", pos)) {
      throw new RejectError(RejectCode.NON_FINITE_NUMBER, "non-finite JSON constant: Infinity");
    }

    // Number
    const numMatch = /^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?/.exec(raw.slice(pos, pos + 128));
    if (numMatch) {
      const lexeme = numMatch[0];
      // Ensure number wasn't truncated at 128 chars
      if (lexeme.length === 128) {
        const fullMatch = /^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?/.exec(raw.slice(pos));
        if (fullMatch) {
          pos += fullMatch[0].length;
          const n = Number(fullMatch[0]);
          if (!Number.isFinite(n)) {
            throw new RejectError(RejectCode.NON_FINITE_NUMBER, `non-finite float overflow: ${fullMatch[0]}`);
          }
          return n;
        }
      }
      pos += lexeme.length;
      const n = Number(lexeme);
      if (!Number.isFinite(n)) {
        throw new RejectError(RejectCode.NON_FINITE_NUMBER, `non-finite float overflow: ${lexeme}`);
      }
      return n;
    }

    throw new RejectError(RejectCode.INVALID_JSON, `unexpected token at position ${pos}`);
  }

  const rootVal = parseValue(0);
  skipWs();
  if (pos !== len) {
    throw new RejectError(RejectCode.INVALID_JSON, "trailing characters after JSON root");
  }
  if (!isPlainObject(rootVal)) {
    throw new RejectError(RejectCode.INVALID_JSON, "top-level JSON value must be an object");
  }
  return rootVal;
}

function scanValuesRecursive(val: unknown, depth = 0): void {
  if (depth > 64) {
    throw new RejectError(RejectCode.INVALID_JSON, "object nesting exceeds safety depth");
  }
  if (val === null || typeof val === "boolean") return;
  if (typeof val === "number") {
    if (!Number.isFinite(val)) {
      throw new RejectError(RejectCode.NON_FINITE_NUMBER, "non-finite number detected");
    }
    return;
  }
  if (typeof val === "string") {
    if (hasUnsafeControlChar(val)) {
      throw new RejectError(RejectCode.UNSAFE_CONTROL_CHAR, "unsafe control or bidi character detected");
    }
    if (utf8ByteLength(val) > MAX_STRING_BYTES_UTF8) {
      throw new RejectError(RejectCode.STRING_TOO_LARGE, `string exceeds ${MAX_STRING_BYTES_UTF8} UTF-8 bytes`);
    }
    return;
  }
  if (Array.isArray(val)) {
    for (const item of val) {
      scanValuesRecursive(item, depth + 1);
    }
    return;
  }
  if (isPlainObject(val)) {
    for (const key of Object.keys(val)) {
      scanValuesRecursive(key, depth + 1);
      scanValuesRecursive(val[key], depth + 1);
    }
    return;
  }
  throw new RejectError(RejectCode.INVALID_JSON, `unsupported value type: ${typeof val}`);
}

function cloneSafe<T>(val: T): T {
  return JSON.parse(JSON.stringify(val)) as T;
}

function validateNodeProps(kind: string, props: unknown, actionIds: Set<string>): void {
  if (!isPlainObject(props)) {
    throw new RejectError(RejectCode.INVALID_PROPS, "node.props must be an object");
  }

  const propKeys = Object.keys(props);
  for (const k of propKeys) {
    if (SPOOFED_PROP_KEYS.has(k)) {
      throw new RejectError(RejectCode.SPOOFED_PROTECTED_CONTROL, `forbidden overlay/protected prop: ${k}`);
    }
  }

  for (const k of propKeys) {
    if (URL_BEARING_PROP_KEYS.has(k)) {
      const val = props[k];
      if (kind === "Image" && k === "artifactRef") {
        if (typeof val !== "string" || !ARTIFACT_REF_RE.test(val)) {
          throw new RejectError(RejectCode.UNSAFE_RESOURCE_REF, "Image.props.artifactRef must match artifact:<id>");
        }
      } else {
        throw new RejectError(RejectCode.UNSAFE_RESOURCE_REF, `unsafe/forbidden URL prop: ${k}`);
      }
    }
  }

  for (const k of propKeys) {
    if (TEXT_PROP_KEYS.has(k)) {
      const val = props[k];
      if (typeof val === "string") {
        if (hasHtmlInjection(val)) {
          throw new RejectError(RejectCode.HTML_INJECTION_FORBIDDEN, `HTML/script injection forbidden in ${k}`);
        }
        if (kind === "RichText" && k === "markdown" && hasUnsafeMarkdownUri(val)) {
          throw new RejectError(RejectCode.UNSAFE_RESOURCE_REF, "unsafe URI scheme in RichText markdown");
        }
      }
    }
  }

  if (hasOwn(props, "binding")) {
    const b = props.binding;
    if (typeof b !== "string" || !isSafeBindingPath(b)) {
      throw new RejectError(RejectCode.UNSAFE_BINDING_PATH, "unsafe or malformed data binding path");
    }
  }

  const allowedKeys = ALLOWED_PROPS_BY_KIND[kind];
  for (const k of propKeys) {
    if (!allowedKeys.has(k)) {
      throw new RejectError(RejectCode.UNKNOWN_FIELD, `unknown prop '${k}' for component kind ${kind}`);
    }
  }

  if (hasOwn(props, "actionId")) {
    const aid = props.actionId;
    if (typeof aid !== "string" || !actionIds.has(aid)) {
      throw new RejectError(RejectCode.INVALID_PROPS, `${kind}.props.actionId references unknown action`);
    }
  }

  switch (kind) {
    case "Text": {
      if (!hasOwn(props, "text") && !hasOwn(props, "binding")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Text requires 'text' or 'binding'");
      }
      if (hasOwn(props, "text") && typeof props.text !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Text.text must be string");
      }
      if (hasOwn(props, "variant") && (typeof props.variant !== "string" || !TEXT_VARIANTS.has(props.variant))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Text.variant");
      }
      if (hasOwn(props, "align") && (typeof props.align !== "string" || !TEXT_ALIGN_VALUES.has(props.align))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Text.align");
      }
      if (hasOwn(props, "truncate") && typeof props.truncate !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Text.truncate must be boolean");
      }
      break;
    }
    case "RichText": {
      if (!hasOwn(props, "markdown") && !hasOwn(props, "binding")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "RichText requires 'markdown' or 'binding'");
      }
      if (hasOwn(props, "markdown") && typeof props.markdown !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "RichText.markdown must be string");
      }
      if (hasOwn(props, "maxPreviewChars")) {
        const mpc = props.maxPreviewChars;
        if (!isInt(mpc) || mpc < 64 || mpc > 50000) {
          throw new RejectError(RejectCode.INVALID_PROPS, "RichText.maxPreviewChars out of range");
        }
      }
      break;
    }
    case "Column": {
      if (hasOwn(props, "gap") && (typeof props.gap !== "string" || !SPACING_VALUES.has(props.gap))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Column.gap");
      }
      if (hasOwn(props, "align") && (typeof props.align !== "string" || !ALIGN_VALUES.has(props.align))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Column.align");
      }
      if (hasOwn(props, "padding") && (typeof props.padding !== "string" || !SPACING_VALUES.has(props.padding))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Column.padding");
      }
      break;
    }
    case "Row": {
      if (hasOwn(props, "gap") && (typeof props.gap !== "string" || !SPACING_VALUES.has(props.gap))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Row.gap");
      }
      if (hasOwn(props, "align") && (typeof props.align !== "string" || !ALIGN_VALUES.has(props.align))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Row.align");
      }
      if (hasOwn(props, "justify") && (typeof props.justify !== "string" || !JUSTIFY_VALUES.has(props.justify))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Row.justify");
      }
      if (hasOwn(props, "wrap") && typeof props.wrap !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Row.wrap must be boolean");
      }
      if (hasOwn(props, "padding") && (typeof props.padding !== "string" || !SPACING_VALUES.has(props.padding))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Row.padding");
      }
      break;
    }
    case "Grid": {
      const cols = props.columns;
      if (!isInt(cols) || cols < 1 || cols > 12) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Grid.columns must be integer 1..12");
      }
      if (hasOwn(props, "gap") && (typeof props.gap !== "string" || !SPACING_VALUES.has(props.gap))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Grid.gap");
      }
      if (hasOwn(props, "padding") && (typeof props.padding !== "string" || !SPACING_VALUES.has(props.padding))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Grid.padding");
      }
      break;
    }
    case "Divider": {
      if (
        hasOwn(props, "orientation") &&
        (typeof props.orientation !== "string" || !DIVIDER_ORIENTATIONS.has(props.orientation))
      ) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Divider.orientation");
      }
      if (hasOwn(props, "label") && typeof props.label !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Divider.label must be string");
      }
      break;
    }
    case "Card": {
      for (const sk of ["title", "subtitle"]) {
        if (hasOwn(props, sk) && typeof props[sk] !== "string") {
          throw new RejectError(RejectCode.INVALID_PROPS, `Card.${sk} must be string`);
        }
      }
      if (hasOwn(props, "variant") && (typeof props.variant !== "string" || !CARD_VARIANTS.has(props.variant))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Card.variant");
      }
      if (hasOwn(props, "padding") && (typeof props.padding !== "string" || !SPACING_VALUES.has(props.padding))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Card.padding");
      }
      break;
    }
    case "Image": {
      if (!hasOwn(props, "artifactRef")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Image requires artifactRef");
      }
      const alt = props.alt;
      if (typeof alt !== "string" || alt.length === 0) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Image requires non-empty alt");
      }
      for (const dim of ["widthPx", "heightPx"]) {
        if (hasOwn(props, dim)) {
          const dv = props[dim];
          if (!isInt(dv) || dv < 1 || dv > 2048) {
            throw new RejectError(RejectCode.INVALID_PROPS, `Image.${dim} must be int 1..2048`);
          }
        }
      }
      if (hasOwn(props, "fit") && (typeof props.fit !== "string" || !IMAGE_FITS.has(props.fit))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Image.fit");
      }
      break;
    }
    case "Badge": {
      if (!hasOwn(props, "label") && !hasOwn(props, "binding")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Badge requires 'label' or 'binding'");
      }
      if (hasOwn(props, "label") && typeof props.label !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Badge.label must be string");
      }
      if (hasOwn(props, "tone") && (typeof props.tone !== "string" || !BADGE_TONES.has(props.tone))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Badge.tone");
      }
      break;
    }
    case "Progress": {
      if (!hasOwn(props, "value") && !hasOwn(props, "binding") && !hasOwn(props, "indeterminate")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Progress requires value, binding, or indeterminate");
      }
      if (hasOwn(props, "value")) {
        const pv = props.value;
        if (!isFiniteNum(pv) || pv < 0) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Progress.value must be non-negative finite number");
        }
      }
      if (hasOwn(props, "max")) {
        const pm = props.max;
        if (!isFiniteNum(pm) || pm <= 0) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Progress.max must be positive finite number");
        }
      }
      if (hasOwn(props, "label") && typeof props.label !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Progress.label must be string");
      }
      if (hasOwn(props, "indeterminate") && typeof props.indeterminate !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Progress.indeterminate must be boolean");
      }
      break;
    }
    case "Table": {
      const colsVal = props.columns;
      if (!Array.isArray(colsVal) || colsVal.length === 0 || colsVal.length > 32) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Table.columns must be non-empty list (<= 32)");
      }
      for (const col of colsVal) {
        if (!isPlainObject(col)) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Table column must be object");
        }
        if (typeof col.key !== "string" || !col.key || typeof col.label !== "string" || !col.label) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Table column requires non-empty key and label");
        }
        if (hasOwn(col, "align") && (typeof col.align !== "string" || !TEXT_ALIGN_VALUES.has(col.align))) {
          throw new RejectError(RejectCode.INVALID_PROPS, "invalid Table column align");
        }
      }
      if (!hasOwn(props, "rows") && !hasOwn(props, "binding")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Table requires 'rows' or 'binding'");
      }
      if (hasOwn(props, "rows")) {
        const rowsVal = props.rows;
        if (!Array.isArray(rowsVal)) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Table.rows must be list");
        }
        if (rowsVal.length > MAX_TABLE_ROWS) {
          throw new RejectError(RejectCode.ROWS_LIMIT_EXCEEDED, `Table.rows ${rowsVal.length} exceeds ${MAX_TABLE_ROWS}`);
        }
        for (const row of rowsVal) {
          if (!isPlainObject(row)) {
            throw new RejectError(RejectCode.INVALID_PROPS, "Table row must be object");
          }
          for (const cellKey of Object.keys(row)) {
            const cell = row[cellKey];
            if (cell !== null && typeof cell !== "string" && typeof cell !== "boolean" && typeof cell !== "number") {
              throw new RejectError(RejectCode.INVALID_PROPS, "Table cell must be primitive");
            }
          }
        }
      }
      if (hasOwn(props, "pageSize")) {
        const ps = props.pageSize;
        if (!isInt(ps) || ps < 1 || ps > 100) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Table.pageSize must be int 1..100");
        }
      }
      if (hasOwn(props, "caption") && typeof props.caption !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Table.caption must be string");
      }
      break;
    }
    case "Chart": {
      if (typeof props.chartType !== "string" || !CHART_TYPES.has(props.chartType)) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Chart.chartType must be 'line' or 'bar'");
      }
      if (!hasOwn(props, "series") && !hasOwn(props, "binding")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Chart requires 'series' or 'binding'");
      }
      if (hasOwn(props, "series")) {
        const series = props.series;
        if (!Array.isArray(series) || series.length === 0 || series.length > 16) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Chart.series must be non-empty list (<= 16)");
        }
        let totalPoints = 0;
        for (const sItem of series) {
          if (!isPlainObject(sItem) || typeof sItem.name !== "string" || !sItem.name) {
            throw new RejectError(RejectCode.INVALID_PROPS, "Chart series requires non-empty name");
          }
          const pts = sItem.points;
          if (!Array.isArray(pts)) {
            throw new RejectError(RejectCode.INVALID_PROPS, "Chart series requires points list");
          }
          totalPoints += pts.length;
          if (totalPoints > MAX_CHART_POINTS) {
            throw new RejectError(
              RejectCode.POINTS_LIMIT_EXCEEDED,
              `Chart total points exceeds ${MAX_CHART_POINTS}`,
            );
          }
          for (const pt of pts) {
            if (!isPlainObject(pt)) {
              throw new RejectError(RejectCode.INVALID_PROPS, "Chart point must be object");
            }
            const px = pt.x;
            const py = pt.y;
            if ((typeof px !== "string" && !isFiniteNum(px)) || !isFiniteNum(py)) {
              throw new RejectError(RejectCode.INVALID_PROPS, "Chart point requires valid x and finite numeric y");
            }
          }
        }
      }
      for (const sk of ["title", "xLabel", "yLabel"]) {
        if (hasOwn(props, sk) && typeof props[sk] !== "string") {
          throw new RejectError(RejectCode.INVALID_PROPS, `Chart.${sk} must be string`);
        }
      }
      break;
    }
    case "Button": {
      if (typeof props.label !== "string" || props.label.length === 0) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Button requires non-empty label");
      }
      if (typeof props.actionId !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Button requires actionId");
      }
      if (hasOwn(props, "variant") && (typeof props.variant !== "string" || !BUTTON_VARIANTS.has(props.variant))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Button.variant");
      }
      if (hasOwn(props, "disabled") && typeof props.disabled !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Button.disabled must be boolean");
      }
      break;
    }
    case "Toggle": {
      if (typeof props.label !== "string" || props.label.length === 0) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Toggle requires non-empty label");
      }
      if (hasOwn(props, "checked") && typeof props.checked !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Toggle.checked must be boolean");
      }
      if (hasOwn(props, "disabled") && typeof props.disabled !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Toggle.disabled must be boolean");
      }
      break;
    }
    case "Select": {
      if (typeof props.label !== "string" || props.label.length === 0) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Select requires non-empty label");
      }
      const opts = props.options;
      if (!Array.isArray(opts) || opts.length === 0 || opts.length > 100) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Select.options must be non-empty list (<= 100)");
      }
      for (const opt of opts) {
        if (!isPlainObject(opt) || typeof opt.value !== "string" || typeof opt.label !== "string") {
          throw new RejectError(RejectCode.INVALID_PROPS, "Select option requires string value and label");
        }
      }
      if (hasOwn(props, "value") && typeof props.value !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Select.value must be string");
      }
      if (hasOwn(props, "disabled") && typeof props.disabled !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Select.disabled must be boolean");
      }
      break;
    }
    case "TextInput": {
      if (typeof props.label !== "string" || props.label.length === 0) {
        throw new RejectError(RejectCode.INVALID_PROPS, "TextInput requires non-empty label");
      }
      for (const sk of ["value", "placeholder"]) {
        if (hasOwn(props, sk) && typeof props[sk] !== "string") {
          throw new RejectError(RejectCode.INVALID_PROPS, `TextInput.${sk} must be string`);
        }
      }
      for (const bk of ["multiline", "disabled"]) {
        if (hasOwn(props, bk) && typeof props[bk] !== "boolean") {
          throw new RejectError(RejectCode.INVALID_PROPS, `TextInput.${bk} must be boolean`);
        }
      }
      if (hasOwn(props, "maxLength")) {
        const ml = props.maxLength;
        if (!isInt(ml) || ml < 1 || ml > 4096) {
          throw new RejectError(RejectCode.INVALID_PROPS, "TextInput.maxLength must be int 1..4096");
        }
      }
      break;
    }
    case "Form": {
      if (typeof props.actionId !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Form requires actionId");
      }
      for (const sk of ["title", "submitLabel"]) {
        if (hasOwn(props, sk) && typeof props[sk] !== "string") {
          throw new RejectError(RejectCode.INVALID_PROPS, `Form.${sk} must be string`);
        }
      }
      if (hasOwn(props, "gap") && (typeof props.gap !== "string" || !SPACING_VALUES.has(props.gap))) {
        throw new RejectError(RejectCode.INVALID_PROPS, "invalid Form.gap");
      }
      break;
    }
    case "Tabs": {
      const tabs = props.tabs;
      if (!Array.isArray(tabs) || tabs.length === 0 || tabs.length > 16) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Tabs.tabs must be non-empty list (<= 16)");
      }
      for (const tab of tabs) {
        if (
          !isPlainObject(tab) ||
          typeof tab.id !== "string" ||
          !tab.id ||
          typeof tab.label !== "string" ||
          !tab.label
        ) {
          throw new RejectError(RejectCode.INVALID_PROPS, "Tabs entry requires non-empty id and label");
        }
      }
      if (hasOwn(props, "activeTabId") && typeof props.activeTabId !== "string") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Tabs.activeTabId must be string");
      }
      break;
    }
    case "Error": {
      if (typeof props.message !== "string" || props.message.length === 0) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Error requires non-empty message");
      }
      for (const sk of ["title", "code"]) {
        if (hasOwn(props, sk) && typeof props[sk] !== "string") {
          throw new RejectError(RejectCode.INVALID_PROPS, `Error.${sk} must be string`);
        }
      }
      if (hasOwn(props, "recoverable") && typeof props.recoverable !== "boolean") {
        throw new RejectError(RejectCode.INVALID_PROPS, "Error.recoverable must be boolean");
      }
      break;
    }
  }
}

function validateSurfaceObject(obj: Record<string, unknown>): CanonicalUiSurfaceV1 {
  scanValuesRecursive(obj);

  for (const fk of FORBIDDEN_AUTHORITY_KEYS) {
    if (hasOwn(obj, fk)) {
      throw new RejectError(RejectCode.FORBIDDEN_AUTHORITY_CLAIM, `client-asserted authority field forbidden: ${fk}`);
    }
  }

  const sv = obj.schemaVersion;
  if (!isInt(sv) || sv !== SCHEMA_VERSION) {
    throw new RejectError(RejectCode.INVALID_SCHEMA_VERSION, `schemaVersion must equal ${SCHEMA_VERSION}`);
  }

  if (obj.catalog !== CATALOG_ID) {
    throw new RejectError(RejectCode.UNKNOWN_CATALOG, `catalog must equal ${CATALOG_ID}`);
  }

  for (const k of Object.keys(obj)) {
    if (!SURFACE_TOP_KEYS.has(k)) {
      throw new RejectError(RejectCode.UNKNOWN_FIELD, `unknown surface field: ${k}`);
    }
  }

  const surfaceId = obj.surfaceId;
  if (typeof surfaceId !== "string" || !IDENTIFIER_RE.test(surfaceId)) {
    throw new RejectError(RejectCode.INVALID_SURFACE_META, "invalid surfaceId");
  }

  const revision = obj.revision;
  if (!isInt(revision) || revision < 1 || revision > 2_147_483_647) {
    throw new RejectError(RejectCode.INVALID_SURFACE_META, "revision must be positive 32-bit integer");
  }

  const root = obj.root;
  if (typeof root !== "string" || !IDENTIFIER_RE.test(root)) {
    throw new RejectError(RejectCode.INVALID_SURFACE_META, "invalid root id");
  }

  const fallbackText = obj.fallbackText;
  if (typeof fallbackText !== "string" || fallbackText.length === 0) {
    throw new RejectError(RejectCode.INVALID_SURFACE_META, "fallbackText must be non-empty string");
  }
  if (hasHtmlInjection(fallbackText)) {
    throw new RejectError(RejectCode.HTML_INJECTION_FORBIDDEN, "HTML injection forbidden in fallbackText");
  }

  if (hasOwn(obj, "title")) {
    const title = obj.title;
    if (typeof title !== "string" || title.length === 0 || title.length > 256) {
      throw new RejectError(RejectCode.INVALID_SURFACE_META, "invalid surface title");
    }
    if (hasHtmlInjection(title)) {
      throw new RejectError(RejectCode.HTML_INJECTION_FORBIDDEN, "HTML injection forbidden in title");
    }
  }

  if (hasOwn(obj, "dataModel")) {
    const dm = obj.dataModel;
    if (!isPlainObject(dm)) {
      throw new RejectError(RejectCode.INVALID_SURFACE_META, "dataModel must be an object");
    }
    const dmBytes = utf8ByteLength(JSON.stringify(dm));
    if (dmBytes > MAX_DATA_MODEL_BYTES_UTF8) {
      throw new RejectError(
        RejectCode.DATA_MODEL_TOO_LARGE,
        `dataModel size ${dmBytes} exceeds ${MAX_DATA_MODEL_BYTES_UTF8} bytes`,
      );
    }
  }

  const nodes = obj.nodes;
  if (!Array.isArray(nodes) || nodes.length === 0) {
    throw new RejectError(RejectCode.INVALID_SURFACE_META, "nodes must be a non-empty list");
  }
  if (nodes.length > MAX_NODES) {
    throw new RejectError(RejectCode.MAX_NODES_EXCEEDED, `nodes count ${nodes.length} exceeds ${MAX_NODES}`);
  }

  const actions = obj.actions;
  if (!Array.isArray(actions)) {
    throw new RejectError(RejectCode.INVALID_SURFACE_META, "actions must be a list");
  }
  if (actions.length > MAX_ACTIONS) {
    throw new RejectError(RejectCode.INVALID_SURFACE_META, `actions count exceeds ${MAX_ACTIONS}`);
  }

  const actionIds = new Set<string>();
  for (const act of actions) {
    if (!isPlainObject(act)) {
      throw new RejectError(RejectCode.INVALID_SURFACE_META, "action entry must be object");
    }
    const actKind = act.kind;
    if (
      (typeof actKind === "string" && SPOOFED_ACTION_KINDS.has(actKind)) ||
      hasOwn(act, "approvalId") ||
      hasOwn(act, "approvalGrant") ||
      hasOwn(act, "bypassApproval")
    ) {
      throw new RejectError(RejectCode.SPOOFED_PROTECTED_CONTROL, `forbidden protected action spoof: ${String(actKind)}`);
    }
    if (typeof actKind !== "string" || !ACTION_KIND_SET.has(actKind)) {
      throw new RejectError(RejectCode.SPOOFED_PROTECTED_CONTROL, `unsupported action kind: ${String(actKind)}`);
    }
    for (const ak of Object.keys(act)) {
      if (!ACTION_KEYS.has(ak)) {
        throw new RejectError(RejectCode.UNKNOWN_FIELD, `unknown action field: ${ak}`);
      }
    }
    const aid = act.id;
    if (typeof aid !== "string" || !IDENTIFIER_RE.test(aid)) {
      throw new RejectError(RejectCode.INVALID_SURFACE_META, "invalid action id");
    }
    if (actionIds.has(aid)) {
      throw new RejectError(RejectCode.INVALID_SURFACE_META, `duplicate action id: ${aid}`);
    }
    actionIds.add(aid);
    if (hasOwn(act, "toolKey")) {
      const tk = act.toolKey;
      if (typeof tk !== "string" || !IDENTIFIER_RE.test(tk)) {
        throw new RejectError(RejectCode.INVALID_SURFACE_META, "invalid action toolKey");
      }
    }
  }

  const nodeMap = new Map<string, Record<string, unknown>>();
  const nodeOrder: string[] = [];

  for (const node of nodes) {
    if (!isPlainObject(node)) {
      throw new RejectError(RejectCode.INVALID_SURFACE_META, "node entry must be object");
    }
    const nid = node.id;
    if (typeof nid !== "string" || !IDENTIFIER_RE.test(nid)) {
      throw new RejectError(RejectCode.INVALID_SURFACE_META, "invalid node id");
    }
    if (nodeMap.has(nid)) {
      throw new RejectError(RejectCode.DUPLICATE_NODE_ID, `duplicate node id: ${nid}`);
    }
    const kind = node.kind;
    if (typeof kind !== "string" || !COMPONENT_KIND_SET.has(kind)) {
      throw new RejectError(RejectCode.UNKNOWN_NODE_KIND, `unknown component kind: ${String(kind)}`);
    }
    for (const nk of Object.keys(node)) {
      if (!NODE_KEYS.has(nk)) {
        throw new RejectError(RejectCode.UNKNOWN_FIELD, `unknown node field: ${nk}`);
      }
    }

    const children = node.children;
    if (children !== undefined && children !== null) {
      if (!Array.isArray(children) || !children.every((c) => typeof c === "string")) {
        throw new RejectError(RejectCode.INVALID_PROPS, "node.children must be list of strings");
      }
      if (children.length > MAX_CHILDREN_PER_NODE) {
        throw new RejectError(
          RejectCode.MAX_CHILDREN_EXCEEDED,
          `node ${nid} has ${children.length} children (max ${MAX_CHILDREN_PER_NODE})`,
        );
      }
      if (!CONTAINER_KIND_SET.has(kind)) {
        throw new RejectError(RejectCode.INVALID_PROPS, `leaf component ${kind} cannot have children`);
      }
    }

    if (hasOwn(node, "props") && node.props !== null && node.props !== undefined) {
      validateNodeProps(kind, node.props, actionIds);
    } else if (REQUIRED_PROPS_KINDS.has(kind)) {
      throw new RejectError(RejectCode.INVALID_PROPS, `component ${kind} requires props`);
    }

    if (kind === "Tabs") {
      const propsObj = node.props as Record<string, unknown>;
      const tabsList = propsObj.tabs as unknown[];
      const tabChildren = Array.isArray(children) ? children : [];
      if (tabsList.length !== tabChildren.length) {
        throw new RejectError(RejectCode.INVALID_PROPS, "Tabs.props.tabs length must equal Tabs.children length");
      }
    }

    nodeMap.set(nid, node);
    nodeOrder.push(nid);
  }

  if (!nodeMap.has(root)) {
    throw new RejectError(RejectCode.MISSING_ROOT, `root node '${root}' not found in nodes`);
  }

  for (const nid of nodeOrder) {
    const children = (nodeMap.get(nid)?.children as string[] | undefined) ?? [];
    for (const cid of children) {
      if (!nodeMap.has(cid)) {
        throw new RejectError(RejectCode.DANGLING_NODE_REF, `dangling child ref '${cid}' on '${nid}'`);
      }
    }
  }

  const visiting = new Set<string>();
  const visited = new Set<string>();

  function dfs(nid: string, depth: number): void {
    if (depth > MAX_DEPTH) {
      throw new RejectError(RejectCode.MAX_DEPTH_EXCEEDED, `tree depth ${depth} exceeds max ${MAX_DEPTH}`);
    }
    visiting.add(nid);
    const children = (nodeMap.get(nid)?.children as string[] | undefined) ?? [];
    for (const cid of children) {
      if (visiting.has(cid)) {
        throw new RejectError(RejectCode.CYCLE_DETECTED, `cycle detected at '${cid}'`);
      }
      if (visited.has(cid)) {
        throw new RejectError(RejectCode.SHARED_PARENT_FORBIDDEN, `shared parent detected for '${cid}'`);
      }
      dfs(cid, depth + 1);
    }
    visiting.delete(nid);
    visited.add(nid);
  }

  dfs(root, 1);

  if (visited.size !== nodeMap.size) {
    for (const nid of nodeOrder) {
      if (!visited.has(nid)) {
        const children = (nodeMap.get(nid)?.children as string[] | undefined) ?? [];
        for (const cid of children) {
          if (visited.has(cid)) {
            throw new RejectError(RejectCode.SHARED_PARENT_FORBIDDEN, `shared parent detected for '${cid}'`);
          }
          if (cid === nid) {
            throw new RejectError(RejectCode.CYCLE_DETECTED, `cycle detected at '${cid}'`);
          }
        }
        throw new RejectError(RejectCode.UNREACHABLE_NODE, `unreachable node '${nid}'`);
      }
    }
  }

  return cloneSafe(obj) as unknown as CanonicalUiSurfaceV1;
}

export function validateSurface(rawOrObj: string | Record<string, unknown>): ValidationResult<CanonicalUiSurfaceV1> {
  try {
    let obj: Record<string, unknown>;
    if (typeof rawOrObj === "string") {
      obj = parseStrictJsonObject(rawOrObj);
    } else if (isPlainObject(rawOrObj)) {
      obj = rawOrObj;
    } else {
      throw new RejectError(RejectCode.INVALID_JSON, "surface input must be JSON string or plain object");
    }
    const normalized = validateSurfaceObject(obj);
    return { valid: true, rejectCode: null, message: null, value: normalized };
  } catch (err) {
    if (err instanceof RejectError) {
      return { valid: false, rejectCode: err.code, message: err.message, value: null };
    }
    throw err;
  }
}

function srgbLuminance(hexColor: string): number {
  const r = Number.parseInt(hexColor.slice(1, 3), 16) / 255;
  const g = Number.parseInt(hexColor.slice(3, 5), 16) / 255;
  const b = Number.parseInt(hexColor.slice(5, 7), 16) / 255;
  const lin = (c: number): number => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

export function contrastRatio(fgHex: string, bgHex: string): number {
  const l1 = srgbLuminance(fgHex);
  const l2 = srgbLuminance(bgHex);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

function containsExternalUrl(val: string): boolean {
  const lower = val.toLowerCase();
  return (
    lower.includes("http://") ||
    lower.includes("https://") ||
    lower.includes("data:") ||
    lower.includes("javascript:") ||
    lower.includes("vbscript:") ||
    lower.includes("file:") ||
    lower.includes("url(")
  );
}

function validateThemeObject(obj: Record<string, unknown>): ThemeManifestV1 {
  scanValuesRecursive(obj);

  const sv = obj.schemaVersion;
  if (!isInt(sv) || sv !== SCHEMA_VERSION) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "theme schemaVersion must be integer 1");
  }

  for (const k of Object.keys(obj)) {
    if (THEME_SPOOFED_KEYS.has(k)) {
      throw new RejectError(RejectCode.THEME_PROTECTED_SHELL_VIOLATION, `forbidden shell override key: ${k}`);
    }
    if (!THEME_TOP_KEYS.has(k)) {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, `unknown theme field: ${k}`);
    }
  }

  for (const req of [
    "id",
    "name",
    "base",
    "colors",
    "radii",
    "spacing",
    "typography",
    "density",
    "motion",
    "opacity",
    "protectedShell",
  ]) {
    if (!hasOwn(obj, req)) {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, `missing theme field: ${req}`);
    }
  }

  if (typeof obj.id !== "string" || !THEME_ID_RE.test(obj.id)) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "invalid theme id");
  }
  if (typeof obj.name !== "string" || obj.name.length === 0 || obj.name.length > 128) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "invalid theme name");
  }
  if (typeof obj.base !== "string" || !THEME_BASES.has(obj.base)) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "invalid theme base");
  }
  if (typeof obj.density !== "string" || !THEME_DENSITIES.has(obj.density)) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "invalid theme density");
  }

  if (hasOwn(obj, "assetRefs")) {
    const assets = obj.assetRefs;
    if (!isPlainObject(assets) || Object.keys(assets).length > 32) {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "assetRefs must be object (<= 32)");
    }
    for (const ak of Object.keys(assets)) {
      const av = assets[ak];
      if (typeof av !== "string") {
        throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, `assetRef ${ak} must be string`);
      }
      if (containsExternalUrl(av) || !THEME_ASSET_REF_RE.test(av)) {
        throw new RejectError(
          RejectCode.THEME_EXTERNAL_URL_FORBIDDEN,
          `theme assetRef '${ak}' must use opaque builtin: or artifact: ref`,
        );
      }
    }
  }

  const ps = obj.protectedShell;
  if (
    !isPlainObject(ps) ||
    Object.keys(ps).length !== THEME_PROTECTED_SHELL_KEYS.size ||
    !Object.keys(ps).every((k) => THEME_PROTECTED_SHELL_KEYS.has(k))
  ) {
    throw new RejectError(RejectCode.THEME_PROTECTED_SHELL_VIOLATION, "protectedShell missing or unknown fields");
  }
  if (!isFiniteNum(ps.minTextContrastRatio) || ps.minTextContrastRatio < 4.5 || ps.minTextContrastRatio > 21) {
    throw new RejectError(RejectCode.THEME_PROTECTED_SHELL_VIOLATION, "minTextContrastRatio must be >= 4.5");
  }
  if (!isFiniteNum(ps.minFocusOutlineWidthPx) || ps.minFocusOutlineWidthPx < 2 || ps.minFocusOutlineWidthPx > 8) {
    throw new RejectError(RejectCode.THEME_PROTECTED_SHELL_VIOLATION, "minFocusOutlineWidthPx must be >= 2");
  }
  if (
    !isFiniteNum(ps.minProtectedButtonFontSizePx) ||
    ps.minProtectedButtonFontSizePx < 12 ||
    ps.minProtectedButtonFontSizePx > 32
  ) {
    throw new RejectError(RejectCode.THEME_PROTECTED_SHELL_VIOLATION, "minProtectedButtonFontSizePx must be >= 12");
  }
  if (!isFiniteNum(ps.minProtectedButtonOpacity) || ps.minProtectedButtonOpacity !== 1) {
    throw new RejectError(RejectCode.THEME_PROTECTED_SHELL_VIOLATION, "minProtectedButtonOpacity must be 1.0");
  }
  if (ps.allowHideApprovalOrStop !== false || ps.allowMutateLayoutShell !== false) {
    throw new RejectError(
      RejectCode.THEME_PROTECTED_SHELL_VIOLATION,
      "protectedShell cannot hide approval/stop or mutate layout",
    );
  }

  const colors = obj.colors;
  if (
    !isPlainObject(colors) ||
    Object.keys(colors).length !== THEME_COLOR_KEYS.size ||
    !Object.keys(colors).every((k) => THEME_COLOR_KEYS.has(k))
  ) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "colors missing or unknown keys");
  }
  for (const ck of THEME_COLOR_OPAQUE_KEYS) {
    const cv = colors[ck];
    if (typeof cv !== "string" || !OPAQUE_HEX_RE.test(cv)) {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, `opaque hex #RRGGBB required for colors.${ck}`);
    }
  }
  for (const ck of THEME_COLOR_ALPHA_KEYS) {
    const cv = colors[ck];
    if (typeof cv !== "string" || !HEX_COLOR_RE.test(cv)) {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, `hex color required for colors.${ck}`);
    }
  }

  const minRatio = Math.max(4.5, ps.minTextContrastRatio);
  for (const bgKey of ["background", "surface", "elevated"]) {
    if (contrastRatio(colors.text as string, colors[bgKey] as string) < minRatio) {
      throw new RejectError(
        RejectCode.THEME_CONTRAST_TOO_LOW,
        `contrast between text and ${bgKey} below ${minRatio}:1`,
      );
    }
  }
  if (contrastRatio(colors.muted as string, colors.background as string) < 3.0) {
    throw new RejectError(RejectCode.THEME_CONTRAST_TOO_LOW, "muted text contrast below 3.0:1");
  }
  if (contrastRatio(colors.onAccent as string, colors.accentSolid as string) < 3.0) {
    throw new RejectError(RejectCode.THEME_CONTRAST_TOO_LOW, "onAccent/accentSolid contrast below 3.0:1");
  }

  const radii = obj.radii;
  if (!isPlainObject(radii) || !THEME_RADII_REQUIRED.every((rk) => hasOwn(radii, rk))) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "radii missing required keys");
  }
  for (const rk of Object.keys(radii)) {
    const rv = radii[rk];
    if (!THEME_RADII_ALLOWED.has(rk) || !isFiniteNum(rv) || rv < 0 || rv > 64) {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, `invalid radius ${rk}`);
    }
  }

  const spacing = obj.spacing;
  if (
    !isPlainObject(spacing) ||
    Object.keys(spacing).length !== THEME_SPACING_KEYS.length ||
    !THEME_SPACING_KEYS.every((sk) => hasOwn(spacing, sk))
  ) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "spacing missing or unknown keys");
  }
  for (const sk of THEME_SPACING_KEYS) {
    const svNum = spacing[sk];
    if (!isFiniteNum(svNum) || svNum < 0 || svNum > 128) {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, `invalid spacing ${sk}`);
    }
  }

  const typo = obj.typography;
  if (
    !isPlainObject(typo) ||
    Object.keys(typo).length !== THEME_TYPOGRAPHY_KEYS.size ||
    !Object.keys(typo).every((k) => THEME_TYPOGRAPHY_KEYS.has(k))
  ) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "typography missing or unknown keys");
  }
  const ff = typo.fontFamily;
  if (typeof ff !== "string" || ff.length === 0 || ff.length > 256) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "invalid fontFamily");
  }
  if (containsExternalUrl(ff) || ff.includes(";") || ff.includes("{") || ff.includes("}")) {
    throw new RejectError(RejectCode.THEME_EXTERNAL_URL_FORBIDDEN, "unsafe fontFamily CSS injection or URL");
  }
  if (!isFiniteNum(typo.baseFontSizePx) || typo.baseFontSizePx < 12 || typo.baseFontSizePx > 24) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "baseFontSizePx must be 12..24");
  }
  if (!isFiniteNum(typo.baseLineHeight) || typo.baseLineHeight < 1.2 || typo.baseLineHeight > 2.5) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "baseLineHeight must be 1.2..2.5");
  }

  const motion = obj.motion;
  if (
    !isPlainObject(motion) ||
    Object.keys(motion).length !== THEME_MOTION_KEYS.size ||
    !Object.keys(motion).every((k) => THEME_MOTION_KEYS.has(k))
  ) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "motion missing or unknown keys");
  }
  if (typeof motion.reducedMotion !== "boolean") {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "reducedMotion must be boolean");
  }
  if (!isInt(motion.transitionMs) || motion.transitionMs < 0 || motion.transitionMs > 1000) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "transitionMs must be int 0..1000");
  }
  if (!isInt(motion.toastDurationMs) || motion.toastDurationMs < 500 || motion.toastDurationMs > 10000) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "toastDurationMs must be int 500..10000");
  }

  const opacity = obj.opacity;
  if (
    !isPlainObject(opacity) ||
    Object.keys(opacity).length !== THEME_OPACITY_KEYS.size ||
    !Object.keys(opacity).every((k) => THEME_OPACITY_KEYS.has(k))
  ) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "opacity missing or unknown keys");
  }
  if (!isFiniteNum(opacity.surface) || opacity.surface < 0.85 || opacity.surface > 1) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "opacity.surface must be 0.85..1.0");
  }
  if (!isFiniteNum(opacity.elevated) || opacity.elevated < 0.9 || opacity.elevated > 1) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "opacity.elevated must be 0.9..1.0");
  }
  if (!isFiniteNum(opacity.backdrop) || opacity.backdrop < 0.2 || opacity.backdrop > 0.95) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "opacity.backdrop must be 0.2..0.95");
  }
  if (!isFiniteNum(opacity.disabled) || opacity.disabled < 0.35 || opacity.disabled > 0.85) {
    throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "opacity.disabled must be 0.35..0.85");
  }

  return cloneSafe(obj) as unknown as ThemeManifestV1;
}

export function validateTheme(rawOrObj: string | Record<string, unknown>): ValidationResult<ThemeManifestV1> {
  try {
    let obj: Record<string, unknown>;
    if (typeof rawOrObj === "string") {
      obj = parseStrictJsonObject(rawOrObj);
    } else if (isPlainObject(rawOrObj)) {
      obj = rawOrObj;
    } else {
      throw new RejectError(RejectCode.THEME_INVALID_MANIFEST, "theme input must be JSON string or plain object");
    }
    const normalized = validateThemeObject(obj);
    return { valid: true, rejectCode: null, message: null, value: normalized };
  } catch (err) {
    if (err instanceof RejectError) {
      return { valid: false, rejectCode: err.code, message: err.message, value: null };
    }
    throw err;
  }
}

function validateActionIntentObject(obj: Record<string, unknown>): ActionIntentV1 {
  scanValuesRecursive(obj);

  for (const fk of FORBIDDEN_AUTHORITY_KEYS) {
    if (hasOwn(obj, fk)) {
      throw new RejectError(RejectCode.FORBIDDEN_AUTHORITY_CLAIM, `client-asserted authority field forbidden: ${fk}`);
    }
  }

  const kind = obj.kind;
  if (typeof kind === "string" && SPOOFED_ACTION_KINDS.has(kind)) {
    throw new RejectError(RejectCode.SPOOFED_PROTECTED_CONTROL, `spoofed protected action kind: ${kind}`);
  }
  if (typeof kind !== "string" || !ACTION_KIND_SET.has(kind)) {
    throw new RejectError(RejectCode.INVALID_ACTION_INTENT, `unsupported action kind: ${String(kind)}`);
  }

  for (const k of Object.keys(obj)) {
    if (!ACTION_INTENT_KEYS.has(k)) {
      throw new RejectError(RejectCode.UNKNOWN_FIELD, `unknown action intent field: ${k}`);
    }
  }

  for (const req of ["surfaceId", "actionId"]) {
    const v = obj[req];
    if (typeof v !== "string" || !IDENTIFIER_RE.test(v)) {
      throw new RejectError(RejectCode.INVALID_ACTION_INTENT, `invalid ${req}`);
    }
  }

  const rev = obj.revision;
  if (!isInt(rev) || rev < 1 || rev > 2_147_483_647) {
    throw new RejectError(RejectCode.INVALID_ACTION_INTENT, "invalid revision");
  }

  const idem = obj.idempotencyKey;
  if (typeof idem !== "string" || idem.length < 8 || !IDENTIFIER_RE.test(idem)) {
    throw new RejectError(RejectCode.INVALID_ACTION_INTENT, "invalid idempotencyKey");
  }

  if (!isPlainObject(obj.payload)) {
    throw new RejectError(RejectCode.INVALID_ACTION_INTENT, "payload must be an object");
  }

  return cloneSafe(obj) as unknown as ActionIntentV1;
}

export function validateActionIntent(rawOrObj: string | Record<string, unknown>): ValidationResult<ActionIntentV1> {
  try {
    let obj: Record<string, unknown>;
    if (typeof rawOrObj === "string") {
      obj = parseStrictJsonObject(rawOrObj);
    } else if (isPlainObject(rawOrObj)) {
      obj = rawOrObj;
    } else {
      throw new RejectError(RejectCode.INVALID_ACTION_INTENT, "action intent must be JSON string or plain object");
    }
    const normalized = validateActionIntentObject(obj);
    return { valid: true, rejectCode: null, message: null, value: normalized };
  } catch (err) {
    if (err instanceof RejectError) {
      return { valid: false, rejectCode: err.code, message: err.message, value: null };
    }
    throw err;
  }
}
