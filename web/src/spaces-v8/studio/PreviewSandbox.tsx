import { type CSSProperties, useCallback, useEffect, useMemo, useRef, useState } from "react";
import SurfaceRenderer from "../../ui-engine/SurfaceRenderer";
import {
  DEFAULT_THEME_ID,
  resolveActiveTheme,
  themeToCssVars,
  validateThemeManifest,
} from "../../ui-engine/themes";
import type { ActionIntentV1, CanonicalUiSurfaceV1, ThemeManifestV1 } from "../../ui-engine/types";
import { validateSurface } from "../../ui-engine/validator";
import type { PreviewSandboxProps } from "./componentContracts";
import type { WcagContrastAuditResult, WcagContrastCheckItem } from "./contracts";
import "./studio-preview.css";

const HEX_COLOR_RE = /^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;
const MAX_DIFF_ITEMS = 80;
const FORBIDDEN_DIFF_KEYS = new Set(["__proto__", "prototype", "constructor"]);

interface RgbaColor {
  readonly r: number;
  readonly g: number;
  readonly b: number;
  readonly a: number;
}

export interface ArtifactDiffItem {
  readonly kind: "added" | "removed" | "changed";
  readonly path: string;
  readonly before?: string;
  readonly after?: string;
}

interface BlockedPreviewEffect {
  readonly actionId: string;
  readonly kind: string;
  readonly surfaceId: string;
  readonly capturedAt: string;
}

function parseHexColor(hex: unknown): RgbaColor | null {
  if (typeof hex !== "string" || !HEX_COLOR_RE.test(hex)) {
    return null;
  }
  const r = Number.parseInt(hex.slice(1, 3), 16);
  const g = Number.parseInt(hex.slice(3, 5), 16);
  const b = Number.parseInt(hex.slice(5, 7), 16);
  const a = hex.length === 9 ? Number.parseInt(hex.slice(7, 9), 16) / 255 : 1;
  return { r, g, b, a };
}

function compositeOver(fg: RgbaColor, bg: RgbaColor): RgbaColor {
  const alpha = fg.a;
  return {
    r: fg.r * alpha + bg.r * (1 - alpha),
    g: fg.g * alpha + bg.g * (1 - alpha),
    b: fg.b * alpha + bg.b * (1 - alpha),
    a: 1,
  };
}

function relativeLuminance(c: RgbaColor): number {
  const lin = (channel: number): number => {
    const norm = channel / 255;
    return norm <= 0.04045 ? norm / 12.92 : ((norm + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * lin(c.r) + 0.7152 * lin(c.g) + 0.0722 * lin(c.b);
}

function computeHexContrastRatio(fgHex: unknown, bgHex: unknown): number | null {
  const fgRaw = parseHexColor(fgHex);
  const bgRaw = parseHexColor(bgHex);
  if (!fgRaw || !bgRaw) return null;
  const bgOpaque = bgRaw.a < 1 ? compositeOver(bgRaw, { r: 0, g: 0, b: 0, a: 1 }) : bgRaw;
  const fgEffective = fgRaw.a < 1 ? compositeOver(fgRaw, bgOpaque) : fgRaw;
  const l1 = relativeLuminance(fgEffective);
  const l2 = relativeLuminance(bgOpaque);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

function isPlainRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === "object" && val !== null && !Array.isArray(val);
}

export function computeThemeContrastAudit(artifact: Record<string, unknown>): WcagContrastAuditResult {
  const colors = isPlainRecord(artifact.colors) ? artifact.colors : null;
  if (!colors) {
    return { allPassed: false, checks: [] };
  }

  const pairs: Array<{
    pairLabel: string;
    fgKey: string;
    bgKey: string;
    minRequired: number;
  }> = [
    { pairLabel: "Primary Text / Background", fgKey: "text", bgKey: "background", minRequired: 4.5 },
    { pairLabel: "Primary Text / Surface", fgKey: "text", bgKey: "surface", minRequired: 4.5 },
    { pairLabel: "Primary Text / Elevated", fgKey: "text", bgKey: "elevated", minRequired: 4.5 },
    { pairLabel: "Muted Text / Background", fgKey: "muted", bgKey: "background", minRequired: 3.0 },
    { pairLabel: "On-Accent / Accent Button", fgKey: "onAccent", bgKey: "accentSolid", minRequired: 3.0 },
    { pairLabel: "Accent / Background", fgKey: "accent", bgKey: "background", minRequired: 3.0 },
    { pairLabel: "Panel Border / Surface", fgKey: "border", bgKey: "surface", minRequired: 1.1 },
  ];

  const checks: WcagContrastCheckItem[] = [];
  for (const pair of pairs) {
    const fgVal = colors[pair.fgKey];
    const bgVal = colors[pair.bgKey];
    const rawRatio = computeHexContrastRatio(fgVal, bgVal);
    if (rawRatio === null) {
      checks.push({
        pairLabel: pair.pairLabel,
        fg: typeof fgVal === "string" ? fgVal : "missing",
        bg: typeof bgVal === "string" ? bgVal : "missing",
        ratio: 0,
        minRequired: pair.minRequired,
        passed: false,
      });
    } else {
      checks.push({
        pairLabel: pair.pairLabel,
        fg: fgVal as string,
        bg: bgVal as string,
        ratio: Math.round(rawRatio * 100) / 100,
        minRequired: pair.minRequired,
        passed: rawRatio >= pair.minRequired,
      });
    }
  }

  return {
    allPassed: checks.length > 0 && checks.every((item) => item.passed),
    checks,
  };
}

function formatDiffScalar(val: unknown): string {
  if (val === undefined) return "undefined";
  if (typeof val === "string") {
    return val.length > 72 ? JSON.stringify(`${val.slice(0, 69)}...`) : JSON.stringify(val);
  }
  if (val === null || typeof val === "number" || typeof val === "boolean") {
    return String(val);
  }
  const serialized = JSON.stringify(val) ?? String(val);
  return serialized.length > 72 ? `${serialized.slice(0, 69)}...` : serialized;
}

function collectLeafValues(
  val: unknown,
  prefix: string,
  out: Map<string, string>,
  depth = 0,
): void {
  if (depth > 16) {
    out.set(prefix || "(root)", formatDiffScalar(val));
    return;
  }
  if (Array.isArray(val)) {
    if (val.length === 0) {
      out.set(prefix || "(root)", "[]");
      return;
    }
    val.forEach((item, idx) => {
      const nextPath = prefix ? `${prefix}[${idx}]` : `[${idx}]`;
      collectLeafValues(item, nextPath, out, depth + 1);
    });
    return;
  }
  if (isPlainRecord(val)) {
    const keys = Object.keys(val).filter((k) => !FORBIDDEN_DIFF_KEYS.has(k)).sort();
    if (keys.length === 0) {
      out.set(prefix || "(root)", "{}");
      return;
    }
    for (const key of keys) {
      const nextPath = prefix ? `${prefix}.${key}` : key;
      collectLeafValues(val[key], nextPath, out, depth + 1);
    }
    return;
  }
  out.set(prefix || "(root)", formatDiffScalar(val));
}

export function computeArtifactDiff(
  baseline: Record<string, unknown>,
  candidate: Record<string, unknown>,
): { readonly items: readonly ArtifactDiffItem[]; readonly truncated: number } {
  const baseMap = new Map<string, string>();
  const candMap = new Map<string, string>();
  collectLeafValues(baseline, "", baseMap);
  collectLeafValues(candidate, "", candMap);

  const allPaths = Array.from(new Set([...baseMap.keys(), ...candMap.keys()])).sort();
  const diffs: ArtifactDiffItem[] = [];

  for (const path of allPaths) {
    const hasBase = baseMap.has(path);
    const hasCand = candMap.has(path);
    if (!hasBase && hasCand) {
      diffs.push({ kind: "added", path, after: candMap.get(path) });
    } else if (hasBase && !hasCand) {
      diffs.push({ kind: "removed", path, before: baseMap.get(path) });
    } else if (hasBase && hasCand) {
      const bVal = baseMap.get(path);
      const cVal = candMap.get(path);
      if (bVal !== cVal) {
        diffs.push({ kind: "changed", path, before: bVal, after: cVal });
      }
    }
  }

  if (diffs.length > MAX_DIFF_ITEMS) {
    return {
      items: diffs.slice(0, MAX_DIFF_ITEMS),
      truncated: diffs.length - MAX_DIFF_ITEMS,
    };
  }
  return { items: diffs, truncated: 0 };
}

function setSyntheticPath(
  target: Record<string, unknown>,
  bindingPath: string,
  syntheticValue: unknown,
): void {
  const parts = bindingPath.split(".");
  if (parts.some((p) => !p || FORBIDDEN_DIFF_KEYS.has(p))) return;
  let cur: Record<string, unknown> = target;
  for (let i = 0; i < parts.length - 1; i++) {
    const seg = parts[i];
    const existing = cur[seg];
    if (existing === undefined) {
      const nextObj: Record<string, unknown> = {};
      cur[seg] = nextObj;
      cur = nextObj;
    } else if (isPlainRecord(existing)) {
      cur = existing;
    } else {
      return;
    }
  }
  const leafKey = parts[parts.length - 1];
  if (!Object.prototype.hasOwnProperty.call(cur, leafKey)) {
    cur[leafKey] = syntheticValue;
  }
}

function buildSyntheticPreviewSurface(surface: CanonicalUiSurfaceV1): CanonicalUiSurfaceV1 {
  const cloned = JSON.parse(JSON.stringify(surface)) as CanonicalUiSurfaceV1 & {
    dataModel?: Record<string, unknown>;
  };
  const dm: Record<string, unknown> = isPlainRecord(cloned.dataModel) ? { ...cloned.dataModel } : {};

  let addedSynthetic = false;
  for (const node of cloned.nodes) {
    const binding = node.props?.binding;
    if (typeof binding !== "string" || !binding) continue;
    let syntheticVal: unknown;
    switch (node.kind) {
      case "Progress":
        syntheticVal = 65;
        break;
      case "Toggle":
        syntheticVal = true;
        break;
      case "Table":
        syntheticVal = [
          { name: "合成サンプル A", status: "準備完了", value: 120 },
          { name: "合成サンプル B", status: "プレビュー", value: 84 },
        ];
        break;
      case "Chart":
        syntheticVal = [
          {
            name: "サンプル系列",
            points: [
              { x: "T1", y: 24 },
              { x: "T2", y: 48 },
              { x: "T3", y: 72 },
            ],
          },
        ];
        break;
      default:
        syntheticVal = "合成サンプルデータ";
        break;
    }
    const before = JSON.stringify(dm);
    setSyntheticPath(dm, binding, syntheticVal);
    if (JSON.stringify(dm) !== before) {
      addedSynthetic = true;
    }
  }

  if (!addedSynthetic) {
    return surface;
  }

  const candidate: CanonicalUiSurfaceV1 = {
    ...cloned,
    dataModel: dm,
  };
  const recheck = validateSurface(candidate as unknown as Record<string, unknown>);
  return recheck.valid && recheck.value ? recheck.value : surface;
}

function safeFormatJson(value: Record<string, unknown>): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return "{}";
  }
}

export function PreviewSandbox(props: PreviewSandboxProps) {
  const {
    packageKind,
    artifact,
    baselineArtifact,
    requestedCapabilities,
    approvedCapabilities,
    artifactSha256,
    repairAttempts = 0,
    errorLog = [],
    onContrastAuditChange,
  } = props;

  const [blockedEffects, setBlockedEffects] = useState<readonly BlockedPreviewEffect[]>([]);

  const artifactSignature = useMemo(() => {
    return `${packageKind}:${artifactSha256 ?? ""}:${safeFormatJson(artifact)}`;
  }, [packageKind, artifactSha256, artifact]);

  useEffect(() => {
    setBlockedEffects([]);
  }, [artifactSignature]);

  const themeValidation = useMemo(() => {
    if (packageKind !== "client-theme") return null;
    return validateThemeManifest(artifact);
  }, [packageKind, artifact]);

  const surfaceValidation = useMemo(() => {
    if (packageKind === "client-theme") return null;
    return validateSurface(artifact);
  }, [packageKind, artifact]);

  const contrastAudit = useMemo<WcagContrastAuditResult | null>(() => {
    if (packageKind !== "client-theme") return null;
    return computeThemeContrastAudit(artifact);
  }, [packageKind, artifact]);

  const onContrastAuditChangeRef = useRef(onContrastAuditChange);
  onContrastAuditChangeRef.current = onContrastAuditChange;
  const lastEmittedAuditRef = useRef<string | null>(null);

  useEffect(() => {
    if (packageKind !== "client-theme" || !contrastAudit) {
      lastEmittedAuditRef.current = null;
      return;
    }
    const sig = JSON.stringify(contrastAudit);
    if (lastEmittedAuditRef.current === sig) return;
    lastEmittedAuditRef.current = sig;
    onContrastAuditChangeRef.current?.(contrastAudit);
  }, [packageKind, contrastAudit]);

  const scopedThemeVars = useMemo<CSSProperties | null>(() => {
    if (packageKind !== "client-theme" || !themeValidation?.valid || !themeValidation.value) {
      return null;
    }
    const resolved = resolveActiveTheme({
      builtInId: DEFAULT_THEME_ID,
      userThemeCandidate: themeValidation.value as unknown as Record<string, unknown>,
    });
    const vars = themeToCssVars(resolved.theme, resolved.componentTokens);
    return vars as unknown as CSSProperties;
  }, [packageKind, themeValidation]);

  const syntheticSurface = useMemo<CanonicalUiSurfaceV1 | null>(() => {
    if (packageKind === "client-theme" || !surfaceValidation?.valid || !surfaceValidation.value) {
      return null;
    }
    return buildSyntheticPreviewSurface(surfaceValidation.value);
  }, [packageKind, surfaceValidation]);

  const handlePreviewActionIntent = useCallback((intent: ActionIntentV1) => {
    setBlockedEffects((prev) => [
      {
        actionId: intent.actionId,
        kind: intent.kind,
        surfaceId: intent.surfaceId,
        capturedAt: new Date().toISOString(),
      },
      ...prev.slice(0, 9),
    ]);
  }, []);

  const handleThemeDryRunClick = useCallback((actionId: string, themeId: string) => {
    setBlockedEffects((prev) => [
      {
        actionId,
        kind: "DryRunThemeSample",
        surfaceId: themeId,
        capturedAt: new Date().toISOString(),
      },
      ...prev.slice(0, 9),
    ]);
  }, []);

  const diffResult = useMemo(() => {
    if (!baselineArtifact) return null;
    return computeArtifactDiff(baselineArtifact, artifact);
  }, [baselineArtifact, artifact]);

  const formattedJson = useMemo(() => safeFormatJson(artifact), [artifact]);

  const approvedCapSet = useMemo(() => {
    return approvedCapabilities ? new Set(approvedCapabilities) : null;
  }, [approvedCapabilities]);

  const newEscalationCount = useMemo(() => {
    return requestedCapabilities.filter((cap) => (approvedCapSet ? !approvedCapSet.has(cap) : true)).length;
  }, [requestedCapabilities, approvedCapSet]);

  const schemaValid =
    packageKind === "client-theme"
      ? Boolean(themeValidation?.valid)
      : Boolean(surfaceValidation?.valid);
  const schemaRejectCode =
    packageKind === "client-theme" ? themeValidation?.rejectCode : surfaceValidation?.rejectCode;
  const schemaRejectMessage =
    packageKind === "client-theme" ? themeValidation?.message : surfaceValidation?.message;

  const latestBlocked = blockedEffects[0] ?? null;
  const validTheme: ThemeManifestV1 | null =
    packageKind === "client-theme" && themeValidation?.valid ? themeValidation.value : null;

  return (
    <div className="v8-preview-sandbox" data-testid="v8-studio-preview-sandbox">
      <div className="v8-preview-header">
        <div className="v8-preview-title-row">
          <span className="v8-preview-kind-pill">{packageKind}</span>
          <strong>ドライラン隔離プレビュー</strong>
        </div>
        <span className="v8-preview-isolation-note">
          合成データのみ使用 / 外部通信なし / 副作用遮断
        </span>
      </div>

      {latestBlocked && (
        <div
          className="v8-preview-blocked-banner"
          role="status"
          aria-live="polite"
          data-testid="v8-preview-blocked-effect"
        >
          <strong>ドライラン捕捉 (副作用なし / 捕捉件数: {blockedEffects.length})</strong>
          <span>{`プレビュー内操作は副作用なしで捕捉されました: ${latestBlocked.actionId}`}</span>
          <span className="v8-preview-blocked-meta">
            {`kind=${latestBlocked.kind} / surface=${latestBlocked.surfaceId}`}
          </span>
        </div>
      )}

      <div className="v8-preview-stage">
        {packageKind === "client-theme" ? (
          validTheme && scopedThemeVars ? (
            <div className="v8-preview-theme-stage" style={scopedThemeVars}>
              <div className="v8-preview-theme-card">
                <div className="v8-preview-theme-card-head">
                  <h4 className="v8-preview-theme-card-title">
                    {validTheme.name} ({validTheme.id})
                  </h4>
                  <span className="v8-preview-theme-badge">
                    base: {validTheme.base} / {validTheme.density}
                  </span>
                </div>
                <p className="v8-preview-theme-muted">
                  合成サンプルカード: スコープ付き CSS カスタム変数のみで描画しています（documentElement 非変更）。
                </p>
                <div className="v8-preview-theme-elevated">
                  <span>本文テキスト ({validTheme.colors.text}) / 背景 ({validTheme.colors.background})</span>
                  <span className="v8-preview-theme-muted">
                    {validTheme.typography.baseFontSizePx}px / {validTheme.motion.transitionMs}ms
                  </span>
                </div>
                <div className="v8-preview-theme-actions">
                  <button
                    type="button"
                    className="v8-preview-theme-btn-primary"
                    onClick={() => handleThemeDryRunClick("preview.theme.primary_sample", validTheme.id)}
                  >
                    Accent ボタン (Dry-Run)
                  </button>
                  <button
                    type="button"
                    className="v8-preview-theme-btn-secondary"
                    onClick={() => handleThemeDryRunClick("preview.theme.secondary_sample", validTheme.id)}
                  >
                    副操作サンプル
                  </button>
                </div>
              </div>
            </div>
          ) : (
            <div className="v8-preview-rejection" role="alert" data-testid="v8-preview-rejection">
              <strong>テーマプレビューを拒否しました</strong>
              <span className="v8-preview-rejection-code">
                {schemaRejectCode ?? "THEME_INVALID_MANIFEST"}
              </span>
              <span>{schemaRejectMessage ?? "テーママニフェストの検証に失敗しました。"}</span>
            </div>
          )
        ) : syntheticSurface ? (
          <SurfaceRenderer
            rawSurface={syntheticSurface}
            safeMode={false}
            onActionIntent={handlePreviewActionIntent}
            testId="v8-preview-surface-renderer"
          />
        ) : (
          <div className="v8-preview-rejection" role="alert" data-testid="v8-preview-rejection">
            <strong>サーフェスプレビューを拒否しました</strong>
            <span className="v8-preview-rejection-code">
              {schemaRejectCode ?? "INVALID_SURFACE"}
            </span>
            <span>{schemaRejectMessage ?? "宣言型UIの検証に失敗しました。"}</span>
          </div>
        )}
      </div>

      {/* 1) Contrast & Schema Audit Panel */}
      <section className="v8-preview-panel" data-testid="v8-preview-audit">
        <div className="v8-preview-panel-head">
          <h5 className="v8-preview-panel-title">1. Contrast &amp; Schema Audit</h5>
          <div className="v8-preview-theme-actions">
            <span className={`v8-preview-status-pill ${schemaValid ? "pass" : "fail"}`}>
              Schema: {schemaValid ? "PASS" : "FAIL"}
            </span>
            {contrastAudit && (
              <span className={`v8-preview-status-pill ${contrastAudit.allPassed ? "pass" : "fail"}`}>
                WCAG AA: {contrastAudit.allPassed ? "PASS" : "FAIL"}
              </span>
            )}
          </div>
        </div>

        <div className="v8-preview-meta-row">
          <span>Repair Attempts: {repairAttempts}</span>
          {schemaRejectCode && <span>Reject Code: {schemaRejectCode}</span>}
          {syntheticSurface && (
            <span>
              Nodes: {syntheticSurface.nodes.length} / Actions: {syntheticSurface.actions.length}
            </span>
          )}
        </div>

        {contrastAudit && (
          <ul className="v8-preview-audit-list">
            {contrastAudit.checks.length === 0 ? (
              <li className="v8-preview-audit-row">
                <span>color トークンが不足しているためコントラスト計算できません。</span>
              </li>
            ) : (
              contrastAudit.checks.map((check) => (
                <li key={check.pairLabel} className="v8-preview-audit-row">
                  <span className="v8-preview-audit-pair">
                    <span
                      className="v8-preview-swatch"
                      style={{
                        color: HEX_COLOR_RE.test(check.fg) ? check.fg : undefined,
                        backgroundColor: HEX_COLOR_RE.test(check.bg) ? check.bg : undefined,
                      }}
                    >
                      Aa
                    </span>
                    <span>{check.pairLabel}</span>
                  </span>
                  <span className="v8-preview-audit-ratio">
                    <span>
                      {`${check.ratio.toFixed(1)}:1 (基準 >= ${check.minRequired.toFixed(1)}:1)`}
                    </span>
                    <span className={`v8-preview-status-pill ${check.passed ? "pass" : "fail"}`}>
                      {check.passed ? "PASS" : "FAIL"}
                    </span>
                  </span>
                </li>
              ))
            )}
          </ul>
        )}

        {errorLog.length > 0 ? (
          <ul className="v8-preview-error-log">
            {errorLog.map((entry, idx) => (
              <li key={`${idx}-${entry.slice(0, 24)}`}>{entry}</li>
            ))}
          </ul>
        ) : (
          <div className="v8-preview-meta-row">errorLog: 0件</div>
        )}
      </section>

      {/* 2) Requested Capabilities & Escalation Panel */}
      <section className="v8-preview-panel" data-testid="v8-preview-capabilities">
        <div className="v8-preview-panel-head">
          <h5 className="v8-preview-panel-title">2. Requested Capabilities &amp; Escalation</h5>
          <span
            className={`v8-preview-status-pill ${
              newEscalationCount > 0 ? "warn" : "pass"
            }`}
          >
            {newEscalationCount > 0
              ? `未承認/新規拡張: ${newEscalationCount}件`
              : "承認済み範囲内"}
          </span>
        </div>

        {requestedCapabilities.length === 0 ? (
          <div className="v8-preview-meta-row">要求された権限はありません (最小権限)</div>
        ) : (
          <ul className="v8-preview-cap-list">
            {requestedCapabilities.map((cap) => {
              const isApproved = approvedCapSet ? approvedCapSet.has(cap) : false;
              const isNew = !isApproved;
              return (
                <li
                  key={cap}
                  className={`v8-preview-cap-item ${isNew ? "is-new-escalation" : ""}`}
                  data-escalation={isNew ? "new" : "approved"}
                >
                  <code>{cap}</code>
                  <span className={`v8-preview-cap-badge ${isApproved ? "approved" : ""}`}>
                    {isApproved ? "承認済み" : approvedCapSet ? "新規要求 (要承認)" : "要承認"}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
      </section>

      {/* 3) Artifact Hash & Diff Inspector */}
      <section className="v8-preview-panel" data-testid="v8-preview-diff">
        <div className="v8-preview-panel-head">
          <h5 className="v8-preview-panel-title">3. Artifact Hash &amp; Diff Inspector</h5>
          {diffResult && (
            <span className="v8-preview-kind-pill">
              差分: {diffResult.items.length}
              {diffResult.truncated > 0 ? `+${diffResult.truncated}` : ""}件
            </span>
          )}
        </div>

        <div className="v8-preview-sha-box">
          <strong>SHA-256:</strong> {artifactSha256 ?? "未設定 / なし"}
        </div>

        {diffResult && (
          <div>
            {diffResult.items.length === 0 ? (
              <div className="v8-preview-meta-row">ベースラインとの差分はありません</div>
            ) : (
              <ul className="v8-preview-diff-list">
                {diffResult.items.map((item) => (
                  <li key={`${item.kind}-${item.path}`} className={`v8-preview-diff-item ${item.kind}`}>
                    {item.kind === "added" && `+ ${item.path}: ${item.after}`}
                    {item.kind === "removed" && `- ${item.path}: ${item.before}`}
                    {item.kind === "changed" && `~ ${item.path}: ${item.before} -> ${item.after}`}
                  </li>
                ))}
                {diffResult.truncated > 0 && (
                  <li className="v8-preview-diff-item">
                    {`... 他 ${diffResult.truncated} 件の差分を省略`}
                  </li>
                )}
              </ul>
            )}
          </div>
        )}

        <pre className="v8-preview-json">
          <code>{formattedJson}</code>
        </pre>
      </section>
    </div>
  );
}

export default PreviewSandbox;
