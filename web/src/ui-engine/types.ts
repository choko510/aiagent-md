export const SCHEMA_VERSION = 1 as const;
export const CATALOG_ID = "aiagent.basic.v1" as const;

export const MAX_SNAPSHOT_BYTES_UTF8 = 262_144;
export const MAX_NODES = 256;
export const MAX_DEPTH = 16;
export const MAX_CHILDREN_PER_NODE = 64;
export const MAX_STRING_BYTES_UTF8 = 8_192;
export const MAX_DATA_MODEL_BYTES_UTF8 = 262_144;
export const MAX_TABLE_ROWS = 500;
export const MAX_CHART_POINTS = 1000;
export const MAX_ACTIONS = 64;

export const MAX_ACTIVE_SURFACES = 16;
export const MAX_GLOBAL_QUEUED_UPDATES = 32;
export const MAX_AGGREGATE_UPDATES_PER_SEC = 30;
export const MIN_SURFACE_UPDATE_INTERVAL_MS = 100;

export const ALLOWED_COMPONENT_KINDS = [
  "Text",
  "RichText",
  "Column",
  "Row",
  "Grid",
  "Divider",
  "Card",
  "Image",
  "Badge",
  "Progress",
  "Table",
  "Chart",
  "Button",
  "Toggle",
  "Select",
  "TextInput",
  "Form",
  "Tabs",
  "Error",
] as const;

export type ComponentKind = (typeof ALLOWED_COMPONENT_KINDS)[number];

export const ALLOWED_ACTION_KINDS = [
  "LocalSelect",
  "LocalToggle",
  "ReadProjection",
  "SubmitForm",
  "ProposeToolIntent",
] as const;

export type ActionKind = (typeof ALLOWED_ACTION_KINDS)[number];

export const RejectCode = {
  INVALID_JSON: "INVALID_JSON",
  PAYLOAD_TOO_LARGE: "PAYLOAD_TOO_LARGE",
  DUPLICATE_JSON_KEY: "DUPLICATE_JSON_KEY",
  NON_FINITE_NUMBER: "NON_FINITE_NUMBER",
  INVALID_SCHEMA_VERSION: "INVALID_SCHEMA_VERSION",
  UNKNOWN_CATALOG: "UNKNOWN_CATALOG",
  INVALID_SURFACE_META: "INVALID_SURFACE_META",
  FORBIDDEN_AUTHORITY_CLAIM: "FORBIDDEN_AUTHORITY_CLAIM",
  SPOOFED_PROTECTED_CONTROL: "SPOOFED_PROTECTED_CONTROL",
  UNKNOWN_NODE_KIND: "UNKNOWN_NODE_KIND",
  UNKNOWN_FIELD: "UNKNOWN_FIELD",
  INVALID_PROPS: "INVALID_PROPS",
  DUPLICATE_NODE_ID: "DUPLICATE_NODE_ID",
  MISSING_ROOT: "MISSING_ROOT",
  DANGLING_NODE_REF: "DANGLING_NODE_REF",
  UNREACHABLE_NODE: "UNREACHABLE_NODE",
  CYCLE_DETECTED: "CYCLE_DETECTED",
  SHARED_PARENT_FORBIDDEN: "SHARED_PARENT_FORBIDDEN",
  MAX_DEPTH_EXCEEDED: "MAX_DEPTH_EXCEEDED",
  MAX_NODES_EXCEEDED: "MAX_NODES_EXCEEDED",
  MAX_CHILDREN_EXCEEDED: "MAX_CHILDREN_EXCEEDED",
  STRING_TOO_LARGE: "STRING_TOO_LARGE",
  DATA_MODEL_TOO_LARGE: "DATA_MODEL_TOO_LARGE",
  ROWS_LIMIT_EXCEEDED: "ROWS_LIMIT_EXCEEDED",
  POINTS_LIMIT_EXCEEDED: "POINTS_LIMIT_EXCEEDED",
  UNSAFE_RESOURCE_REF: "UNSAFE_RESOURCE_REF",
  UNSAFE_BINDING_PATH: "UNSAFE_BINDING_PATH",
  UNSAFE_CONTROL_CHAR: "UNSAFE_CONTROL_CHAR",
  HTML_INJECTION_FORBIDDEN: "HTML_INJECTION_FORBIDDEN",
  THEME_INVALID_MANIFEST: "THEME_INVALID_MANIFEST",
  THEME_CONTRAST_TOO_LOW: "THEME_CONTRAST_TOO_LOW",
  THEME_EXTERNAL_URL_FORBIDDEN: "THEME_EXTERNAL_URL_FORBIDDEN",
  THEME_PROTECTED_SHELL_VIOLATION: "THEME_PROTECTED_SHELL_VIOLATION",
  INVALID_ACTION_INTENT: "INVALID_ACTION_INTENT",
  INVALID_STREAM_PATCH: "INVALID_STREAM_PATCH",
  DUPLICATE_STREAM_SEQ: "DUPLICATE_STREAM_SEQ",
  OUT_OF_ORDER_STREAM_SEQ: "OUT_OF_ORDER_STREAM_SEQ",
  BASE_REVISION_MISMATCH: "BASE_REVISION_MISMATCH",
  MAX_ACTIVE_SURFACES_EXCEEDED: "MAX_ACTIVE_SURFACES_EXCEEDED",
  QUEUE_OVERFLOW: "QUEUE_OVERFLOW",
} as const;

export type RejectCode = (typeof RejectCode)[keyof typeof RejectCode];

export interface UiNode {
  readonly id: string;
  readonly kind: ComponentKind;
  readonly children?: readonly string[];
  readonly props?: Readonly<Record<string, unknown>>;
}

export interface UiAction {
  readonly id: string;
  readonly kind: ActionKind;
  readonly label?: string;
  readonly target?: string;
  readonly toolKey?: string;
  readonly requiresConfirmation?: boolean;
  readonly defaults?: Readonly<Record<string, unknown>>;
}

export interface CanonicalUiSurfaceV1 {
  readonly schemaVersion: 1;
  readonly catalog: typeof CATALOG_ID;
  readonly surfaceId: string;
  readonly revision: number;
  readonly root: string;
  readonly title?: string;
  readonly fallbackText: string;
  readonly nodes: readonly UiNode[];
  readonly actions: readonly UiAction[];
  readonly dataModel?: Readonly<Record<string, unknown>>;
}

export interface ThemeManifestV1 {
  readonly schemaVersion: 1;
  readonly id: string;
  readonly name: string;
  readonly base: "dark" | "light" | "oled" | "high_contrast";
  readonly colors: Readonly<Record<string, string>>;
  readonly radii: Readonly<Record<string, number>>;
  readonly spacing: Readonly<Record<string, number>>;
  readonly typography: {
    readonly fontFamily: string;
    readonly baseFontSizePx: number;
    readonly baseLineHeight: number;
  };
  readonly density: "compact" | "comfortable" | "spacious";
  readonly motion: {
    readonly reducedMotion: boolean;
    readonly transitionMs: number;
    readonly toastDurationMs: number;
  };
  readonly opacity: {
    readonly surface: number;
    readonly elevated: number;
    readonly backdrop: number;
    readonly disabled: number;
  };
  readonly assetRefs?: Readonly<Record<string, string>>;
  readonly protectedShell: {
    readonly minTextContrastRatio: number;
    readonly minFocusOutlineWidthPx: number;
    readonly minProtectedButtonFontSizePx: number;
    readonly minProtectedButtonOpacity: number;
    readonly allowHideApprovalOrStop: false;
    readonly allowMutateLayoutShell: false;
  };
}

export interface ActionIntentV1 {
  readonly surfaceId: string;
  readonly revision: number;
  readonly actionId: string;
  readonly kind: ActionKind;
  readonly idempotencyKey: string;
  readonly payload: Readonly<Record<string, unknown>>;
}

export interface ValidationResult<T> {
  readonly valid: boolean;
  readonly rejectCode: RejectCode | null;
  readonly message: string | null;
  readonly value: T | null;
}

export type StreamPatchOp =
  | { readonly op: "replace_data_model"; readonly dataModel: Readonly<Record<string, unknown>> }
  | { readonly op: "set_fallback_text"; readonly fallbackText: string }
  | { readonly op: "update_node_props"; readonly nodeId: string; readonly props: Readonly<Record<string, unknown>> }
  | { readonly op: "replace_node"; readonly node: UiNode }
  | { readonly op: "upsert_node"; readonly node: UiNode }
  | { readonly op: "remove_node"; readonly nodeId: string };

export interface StreamSnapshotFrame {
  readonly kind: "snapshot";
  readonly surfaceId: string;
  readonly seq: number;
  readonly revision?: number;
  readonly surface: CanonicalUiSurfaceV1 | string;
}

export interface StreamPatchFrame {
  readonly kind: "patch";
  readonly surfaceId: string;
  readonly seq: number;
  readonly baseRevision: number;
  readonly revision: number;
  readonly ops: readonly StreamPatchOp[];
}

export type StreamFrame = StreamSnapshotFrame | StreamPatchFrame;

export interface SurfaceStreamState {
  readonly surfaceId: string;
  lastSeq: number | null;
  lastValidSurface: CanonicalUiSurfaceV1 | null;
  needsResync: boolean;
  lastErrorCode: RejectCode | null;
}

export interface StreamApplyResult {
  readonly accepted: boolean;
  readonly surfaceId: string;
  readonly revision: number | null;
  readonly lastSeq: number | null;
  readonly needsResync: boolean;
  readonly rejectCode: RejectCode | null;
  readonly message: string | null;
}
