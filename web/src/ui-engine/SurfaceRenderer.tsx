import React, { Component, type CSSProperties, type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import SafeMarkdown from "../components/SafeMarkdown";
import { extractSafeFallbackText } from "./safeStart";
import {
  type ActionIntentV1,
  type CanonicalUiSurfaceV1,
  MAX_TABLE_ROWS,
  type UiAction,
  type UiNode,
} from "./types";
import { validateActionIntent, validateSurface } from "./validator";

export interface SurfaceRendererProps {
  readonly rawSurface: string | Record<string, unknown> | CanonicalUiSurfaceV1;
  readonly safeMode?: boolean;
  readonly onActionIntent?: (intent: ActionIntentV1) => void;
  readonly onResolveArtifact?: (artifactRef: string) => string | null;
  readonly onValidationFailure?: (info: { code: string; message: string }) => void;
  readonly testId?: string;
}

const SPACING_PX: Record<string, number> = {
  none: 0,
  xs: 4,
  sm: 8,
  md: 12,
  lg: 16,
};

const FORBIDDEN_PATH_SEGMENTS = new Set(["__proto__", "prototype", "constructor"]);

function resolveBinding(dataModel: Record<string, unknown>, path: unknown): unknown {
  if (typeof path !== "string" || !path) return undefined;
  const parts = path.split(".");
  let cur: unknown = dataModel;
  for (const part of parts) {
    if (FORBIDDEN_PATH_SEGMENTS.has(part)) return undefined;
    if (typeof cur !== "object" || cur === null || Array.isArray(cur)) return undefined;
    const obj = cur as Record<string, unknown>;
    if (!Object.prototype.hasOwnProperty.call(obj, part)) return undefined;
    cur = obj[part];
  }
  return cur;
}

function setBindingValue(
  dataModel: Record<string, unknown>,
  path: string,
  value: unknown,
): Record<string, unknown> {
  const parts = path.split(".");
  if (parts.some((p) => FORBIDDEN_PATH_SEGMENTS.has(p) || !p)) {
    return dataModel;
  }
  const clone = JSON.parse(JSON.stringify(dataModel)) as Record<string, unknown>;
  let cur: Record<string, unknown> = clone;
  for (let i = 0; i < parts.length - 1; i++) {
    const p = parts[i];
    const next = cur[p];
    if (typeof next !== "object" || next === null || Array.isArray(next)) {
      cur[p] = {};
    }
    cur = cur[p] as Record<string, unknown>;
  }
  cur[parts[parts.length - 1]] = value;
  return clone;
}

interface ErrorBoundaryProps {
  readonly fallbackText: string;
  readonly surfaceId: string;
  readonly children: ReactNode;
}

interface ErrorBoundaryState {
  readonly hasError: boolean;
  readonly errorMessage: string | null;
}

class SurfaceErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, errorMessage: null };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return {
      hasError: true,
      errorMessage: error.message || "Surface render error",
    };
  }

  override componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (prevProps.surfaceId !== this.props.surfaceId || prevProps.fallbackText !== this.props.fallbackText) {
      if (this.state.hasError) {
        this.setState({ hasError: false, errorMessage: null });
      }
    }
  }

  override render(): ReactNode {
    if (this.state.hasError) {
      return (
        <SurfaceFallbackView
          code="SURFACE_RENDER_BOUNDARY"
          message={this.state.errorMessage ?? "Render boundary caught an unexpected error."}
          fallbackText={this.props.fallbackText}
        />
      );
    }
    return this.props.children;
  }
}

function SurfaceFallbackView({
  code,
  message,
  fallbackText,
}: {
  readonly code: string;
  readonly message: string;
  readonly fallbackText: string;
}) {
  return (
    <div className="v8-surface-fallback" data-testid="surface-fallback-view">
      <div className="v8-surface-error-banner" role="alert" data-testid="surface-fallback-banner">
        <strong>Surface Rejected / Degraded ({code})</strong>
        <span>{message}</span>
      </div>
      <div className="v8-surface-fallback-text" data-testid="surface-fallback-text">
        {fallbackText}
      </div>
    </div>
  );
}

interface RenderContext {
  readonly surface: CanonicalUiSurfaceV1;
  readonly nodeMap: ReadonlyMap<string, UiNode>;
  readonly actionMap: ReadonlyMap<string, UiAction>;
  readonly dataModel: Record<string, unknown>;
  readonly updateDataBinding: (bindingPath: string | undefined, value: unknown) => void;
  readonly dispatchAction: (actionId: string | undefined, payload: Record<string, unknown>) => void;
  readonly onResolveArtifact?: (artifactRef: string) => string | null;
}

function TableNodeView({ node, ctx }: { readonly node: UiNode; readonly ctx: RenderContext }) {
  const props = node.props ?? {};
  const columns = (props.columns as Array<{ key: string; label: string; align?: string }>) ?? [];
  const boundRows = props.binding ? resolveBinding(ctx.dataModel, props.binding) : undefined;
  const rawRows = Array.isArray(boundRows)
    ? (boundRows as Record<string, unknown>[])
    : ((props.rows as Record<string, unknown>[]) ?? []);
  const clampedRows = rawRows.slice(0, MAX_TABLE_ROWS);
  const pageSize =
    typeof props.pageSize === "number" && Number.isInteger(props.pageSize)
      ? Math.max(1, Math.min(100, props.pageSize))
      : 10;
  const [page, setPage] = useState(0);
  const totalPages = Math.max(1, Math.ceil(clampedRows.length / pageSize));
  const safePage = Math.min(page, totalPages - 1);
  const visibleRows = clampedRows.slice(safePage * pageSize, (safePage + 1) * pageSize);

  return (
    <div className="v8-ir-table-wrap" data-ir-kind="Table" data-ir-node-id={node.id}>
      <table className="v8-ir-table">
        {typeof props.caption === "string" && <caption>{props.caption}</caption>}
        <thead>
          <tr>
            {columns.map((col) => (
              <th key={col.key} style={{ textAlign: (col.align as CSSProperties["textAlign"]) ?? "start" }}>
                {col.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {visibleRows.length === 0 ? (
            <tr>
              <td colSpan={Math.max(1, columns.length)} className="v8-ir-muted">
                データがありません
              </td>
            </tr>
          ) : (
            visibleRows.map((row, rIdx) => (
              <tr key={`${node.id}-r-${safePage * pageSize + rIdx}`}>
                {columns.map((col) => {
                  const val = row[col.key];
                  return (
                    <td
                      key={col.key}
                      style={{ textAlign: (col.align as CSSProperties["textAlign"]) ?? "start" }}
                    >
                      {val === null || val === undefined ? "-" : String(val)}
                    </td>
                  );
                })}
              </tr>
            ))
          )}
        </tbody>
      </table>
      {totalPages > 1 && (
        <div className="v8-ir-table-pager">
          <button
            type="button"
            className="v8-ir-btn v8-ir-btn-secondary"
            disabled={safePage === 0}
            onClick={() => setPage((p) => Math.max(0, p - 1))}
          >
            前へ
          </button>
          <span>
            {safePage + 1} / {totalPages} ({clampedRows.length}件)
          </span>
          <button
            type="button"
            className="v8-ir-btn v8-ir-btn-secondary"
            disabled={safePage >= totalPages - 1}
            onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}
          >
            次へ
          </button>
        </div>
      )}
    </div>
  );
}

function ChartNodeView({ node, ctx }: { readonly node: UiNode; readonly ctx: RenderContext }) {
  const props = node.props ?? {};
  const chartType = props.chartType === "line" ? "line" : "bar";
  const title = typeof props.title === "string" ? props.title : undefined;
  const xLabel = typeof props.xLabel === "string" ? props.xLabel : undefined;
  const yLabel = typeof props.yLabel === "string" ? props.yLabel : undefined;
  const boundSeries = props.binding ? resolveBinding(ctx.dataModel, props.binding) : undefined;
  const series = (
    Array.isArray(boundSeries) ? boundSeries : (props.series as unknown[]) ?? []
  ) as Array<{ name: string; points: Array<{ x: string | number; y: number }> }>;

  const primary = series[0];
  const points = primary?.points ?? [];
  const w = 420;
  const h = 190;
  const padL = 44;
  const padR = 16;
  const padT = 18;
  const padB = 34;
  const innerW = w - padL - padR;
  const innerH = h - padT - padB;

  const allY = series.flatMap((s) => s.points.map((p) => (Number.isFinite(p.y) ? p.y : 0)));
  const maxY = Math.max(1, ...allY);
  const minY = Math.min(0, ...allY);
  const spanY = Math.max(1, maxY - minY);

  const palette = ["var(--v8-accent-solid)", "var(--v8-success)", "var(--v8-info)", "var(--v8-warning)"];

  return (
    <div className="v8-ir-chart" data-ir-kind="Chart" data-ir-node-id={node.id}>
      {title && <div className="v8-ir-chart-title">{title}</div>}
      <svg
        viewBox={`0 0 ${w} ${h}`}
        className="v8-ir-chart-svg"
        role="img"
        aria-label={title ?? `${chartType} chart`}
      >
        <line x1={padL} y1={padT} x2={padL} y2={h - padB} stroke="var(--v8-border)" strokeWidth="1" />
        <line x1={padL} y1={h - padB} x2={w - padR} y2={h - padB} stroke="var(--v8-border)" strokeWidth="1" />
        {[0, 0.5, 1].map((frac) => {
          const yPos = padT + innerH * (1 - frac);
          const val = Math.round(minY + spanY * frac);
          return (
            <g key={`grid-${frac}`}>
              <line x1={padL} y1={yPos} x2={w - padR} y2={yPos} stroke="var(--v8-border)" strokeDasharray="3 3" />
              <text x={padL - 6} y={yPos + 4} textAnchor="end" fontSize="10" fill="var(--v8-muted)">
                {val}
              </text>
            </g>
          );
        })}

        {chartType === "bar" && points.length > 0 && (() => {
          const slotW = innerW / points.length;
          const barW = Math.max(6, Math.min(36, slotW * 0.62));
          return points.map((pt, idx) => {
            const val = Number.isFinite(pt.y) ? pt.y : 0;
            const norm = (val - minY) / spanY;
            const barH = Math.max(1, norm * innerH);
            const xPos = padL + idx * slotW + (slotW - barW) / 2;
            const yPos = h - padB - barH;
            return (
              <g key={`bar-${idx}`}>
                <rect
                  x={xPos}
                  y={yPos}
                  width={barW}
                  height={barH}
                  rx="3"
                  fill={palette[0]}
                >
                  <title>{`${String(pt.x)}: ${val}`}</title>
                </rect>
                <text
                  x={xPos + barW / 2}
                  y={h - padB + 14}
                  textAnchor="middle"
                  fontSize="10"
                  fill="var(--v8-muted)"
                >
                  {String(pt.x).slice(0, 8)}
                </text>
              </g>
            );
          });
        })()}

        {chartType === "line" &&
          series.map((sItem, sIdx) => {
            const pts = sItem.points ?? [];
            if (pts.length === 0) return null;
            const coords = pts.map((pt, idx) => {
              const xPos = pts.length === 1 ? padL + innerW / 2 : padL + (idx / (pts.length - 1)) * innerW;
              const val = Number.isFinite(pt.y) ? pt.y : 0;
              const yPos = h - padB - ((val - minY) / spanY) * innerH;
              return { xPos, yPos, label: String(pt.x), val };
            });
            const polyPoints = coords.map((c) => `${c.xPos.toFixed(1)},${c.yPos.toFixed(1)}`).join(" ");
            const color = palette[sIdx % palette.length];
            return (
              <g key={`line-${sItem.name}`}>
                <polyline fill="none" stroke={color} strokeWidth="2.2" points={polyPoints} />
                {coords.map((c, idx) => (
                  <g key={`pt-${idx}`}>
                    <circle cx={c.xPos} cy={c.yPos} r="3.5" fill={color}>
                      <title>{`${sItem.name} (${c.label}): ${c.val}`}</title>
                    </circle>
                    {sIdx === 0 && (
                      <text
                        x={c.xPos}
                        y={h - padB + 14}
                        textAnchor="middle"
                        fontSize="10"
                        fill="var(--v8-muted)"
                      >
                        {c.label.slice(0, 8)}
                      </text>
                    )}
                  </g>
                ))}
              </g>
            );
          })}

        {yLabel && (
          <text x={8} y={12} fontSize="10" fill="var(--v8-muted)">
            {yLabel}
          </text>
        )}
        {xLabel && (
          <text x={w - padR} y={h - 4} textAnchor="end" fontSize="10" fill="var(--v8-muted)">
            {xLabel}
          </text>
        )}
      </svg>
    </div>
  );
}

function TabsNodeView({ node, ctx }: { readonly node: UiNode; readonly ctx: RenderContext }) {
  const props = node.props ?? {};
  const tabs = (props.tabs as Array<{ id: string; label: string }>) ?? [];
  const childIds = node.children ?? [];
  const initialId =
    typeof props.activeTabId === "string" && tabs.some((t) => t.id === props.activeTabId)
      ? props.activeTabId
      : (tabs[0]?.id ?? "");
  const [activeId, setActiveId] = useState(initialId);
  const actionId = typeof props.actionId === "string" ? props.actionId : undefined;

  useEffect(() => {
    setActiveId(initialId);
  }, [initialId]);

  const activeIdx = Math.max(
    0,
    tabs.findIndex((t) => t.id === activeId),
  );
  const activeTab = tabs[activeIdx];
  const activeChildId = childIds[activeIdx];

  const selectTab = (tabId: string) => {
    setActiveId(tabId);
    ctx.dispatchAction(actionId, { activeTabId: tabId });
  };

  return (
    <div className="v8-ir-tabs" data-ir-kind="Tabs" data-ir-node-id={node.id}>
      <div
        className="v8-ir-tablist"
        role="tablist"
        aria-label={`Tabs ${node.id}`}
      >
        {tabs.map((tab, idx) => {
          const selected = tab.id === activeTab?.id;
          const tabElId = `${ctx.surface.surfaceId}-${node.id}-tab-${tab.id}`;
          const panelElId = `${ctx.surface.surfaceId}-${node.id}-panel-${tab.id}`;
          return (
            <button
              key={tab.id}
              id={tabElId}
              type="button"
              role="tab"
              aria-selected={selected}
              aria-controls={panelElId}
              tabIndex={selected ? 0 : -1}
              className={`v8-ir-tab ${selected ? "active" : ""}`}
              onClick={() => selectTab(tab.id)}
              onKeyDown={(e) => {
                if (e.key === "ArrowRight") {
                  e.preventDefault();
                  const next = tabs[(idx + 1) % tabs.length];
                  if (next) selectTab(next.id);
                } else if (e.key === "ArrowLeft") {
                  e.preventDefault();
                  const prev = tabs[(idx - 1 + tabs.length) % tabs.length];
                  if (prev) selectTab(prev.id);
                }
              }}
            >
              {tab.label}
            </button>
          );
        })}
      </div>
      {activeTab && activeChildId && (
        <div
          id={`${ctx.surface.surfaceId}-${node.id}-panel-${activeTab.id}`}
          role="tabpanel"
          aria-labelledby={`${ctx.surface.surfaceId}-${node.id}-tab-${activeTab.id}`}
          className="v8-ir-tabpanel"
        >
          {renderIrNode(activeChildId, ctx)}
        </div>
      )}
    </div>
  );
}

function TextInputNodeView({ node, ctx }: { readonly node: UiNode; readonly ctx: RenderContext }) {
  const props = node.props ?? {};
  const binding = typeof props.binding === "string" ? props.binding : undefined;
  const bound = binding ? resolveBinding(ctx.dataModel, binding) : undefined;
  const initialVal =
    typeof bound === "string" ? bound : typeof props.value === "string" ? props.value : "";
  const [localValue, setLocalValue] = useState(initialVal);
  const composingRef = useRef(false);

  useEffect(() => {
    setLocalValue(initialVal);
  }, [initialVal]);

  const label = String(props.label ?? "入力");
  const placeholder = typeof props.placeholder === "string" ? props.placeholder : undefined;
  const multiline = Boolean(props.multiline);
  const disabled = Boolean(props.disabled);
  const maxLength = typeof props.maxLength === "number" ? props.maxLength : 4096;
  const actionId = typeof props.actionId === "string" ? props.actionId : undefined;
  const inputId = `${ctx.surface.surfaceId}-${node.id}-input`;

  const handleChange = (next: string) => {
    setLocalValue(next);
    if (binding) {
      ctx.updateDataBinding(binding, next);
    }
  };

  return (
    <label className="v8-ir-field" htmlFor={inputId} data-ir-kind="TextInput" data-ir-node-id={node.id}>
      <span className="v8-ir-field-label">{label}</span>
      {multiline ? (
        <textarea
          id={inputId}
          className="v8-ir-input"
          value={localValue}
          placeholder={placeholder}
          maxLength={maxLength}
          disabled={disabled}
          rows={3}
          onCompositionStart={() => {
            composingRef.current = true;
          }}
          onCompositionEnd={() => {
            composingRef.current = false;
          }}
          onChange={(e) => handleChange(e.target.value)}
          onBlur={() => {
            if (actionId) ctx.dispatchAction(actionId, { value: localValue });
          }}
        />
      ) : (
        <input
          id={inputId}
          type="text"
          className="v8-ir-input"
          value={localValue}
          placeholder={placeholder}
          maxLength={maxLength}
          disabled={disabled}
          autoComplete="off"
          onCompositionStart={() => {
            composingRef.current = true;
          }}
          onCompositionEnd={() => {
            composingRef.current = false;
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (composingRef.current || e.nativeEvent.isComposing || e.keyCode === 229)) {
              e.preventDefault();
            }
          }}
          onChange={(e) => handleChange(e.target.value)}
          onBlur={() => {
            if (actionId) ctx.dispatchAction(actionId, { value: localValue });
          }}
        />
      )}
    </label>
  );
}

function renderIrNode(nodeId: string, ctx: RenderContext): ReactNode {
  const node = ctx.nodeMap.get(nodeId);
  if (!node) return null;
  const props = node.props ?? {};
  const children = (node.children ?? []).map((cid) => (
    <React.Fragment key={cid}>{renderIrNode(cid, ctx)}</React.Fragment>
  ));

  switch (node.kind) {
    case "Text": {
      const bound = props.binding ? resolveBinding(ctx.dataModel, props.binding) : undefined;
      const content = bound !== undefined ? String(bound) : String(props.text ?? "");
      const variant = typeof props.variant === "string" ? props.variant : "body";
      const align = typeof props.align === "string" ? (props.align as CSSProperties["textAlign"]) : undefined;
      const truncate = Boolean(props.truncate);
      return (
        <div
          className={`v8-ir-text v8-ir-text-${variant} ${truncate ? "v8-ir-truncate" : ""}`}
          style={align ? { textAlign: align } : undefined}
          data-ir-kind="Text"
          data-ir-node-id={node.id}
        >
          {content}
        </div>
      );
    }

    case "RichText": {
      const bound = props.binding ? resolveBinding(ctx.dataModel, props.binding) : undefined;
      const md = bound !== undefined ? String(bound) : String(props.markdown ?? "");
      const maxPreviewChars =
        typeof props.maxPreviewChars === "number" ? props.maxPreviewChars : 12000;
      return (
        <div className="v8-ir-richtext" data-ir-kind="RichText" data-ir-node-id={node.id}>
          <SafeMarkdown text={md} maxPreviewChars={maxPreviewChars} />
        </div>
      );
    }

    case "Column": {
      const gap = SPACING_PX[String(props.gap ?? "sm")] ?? 8;
      const padding = SPACING_PX[String(props.padding ?? "none")] ?? 0;
      const align =
        props.align === "center"
          ? "center"
          : props.align === "end"
            ? "flex-end"
            : props.align === "start"
              ? "flex-start"
              : "stretch";
      return (
        <div
          className="v8-ir-column"
          style={{ gap, padding, alignItems: align }}
          data-ir-kind="Column"
          data-ir-node-id={node.id}
        >
          {children}
        </div>
      );
    }

    case "Row": {
      const gap = SPACING_PX[String(props.gap ?? "sm")] ?? 8;
      const padding = SPACING_PX[String(props.padding ?? "none")] ?? 0;
      const align =
        props.align === "center"
          ? "center"
          : props.align === "end"
            ? "flex-end"
            : props.align === "stretch"
              ? "stretch"
              : "flex-start";
      const justify =
        props.justify === "between"
          ? "space-between"
          : props.justify === "center"
            ? "center"
            : props.justify === "end"
              ? "flex-end"
              : "flex-start";
      return (
        <div
          className="v8-ir-row"
          style={{
            gap,
            padding,
            alignItems: align,
            justifyContent: justify,
            flexWrap: props.wrap ? "wrap" : "nowrap",
          }}
          data-ir-kind="Row"
          data-ir-node-id={node.id}
        >
          {children}
        </div>
      );
    }

    case "Grid": {
      const cols = typeof props.columns === "number" ? Math.max(1, Math.min(12, props.columns)) : 2;
      const gap = SPACING_PX[String(props.gap ?? "sm")] ?? 8;
      const padding = SPACING_PX[String(props.padding ?? "none")] ?? 0;
      return (
        <div
          className="v8-ir-grid"
          style={{
            gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))`,
            gap,
            padding,
          }}
          data-ir-kind="Grid"
          data-ir-node-id={node.id}
        >
          {children}
        </div>
      );
    }

    case "Divider": {
      const vertical = props.orientation === "vertical";
      const label = typeof props.label === "string" ? props.label : null;
      if (vertical) {
        return <div className="v8-ir-divider-v" role="separator" aria-orientation="vertical" data-ir-kind="Divider" data-ir-node-id={node.id} />;
      }
      return (
        <div className="v8-ir-divider-h" role="separator" aria-orientation="horizontal" data-ir-kind="Divider" data-ir-node-id={node.id}>
          <hr />
          {label && <span>{label}</span>}
          {label && <hr />}
        </div>
      );
    }

    case "Card": {
      const variant = typeof props.variant === "string" ? props.variant : "default";
      const padding = SPACING_PX[String(props.padding ?? "md")] ?? 12;
      return (
        <section
          className={`v8-ir-card v8-ir-card-${variant}`}
          style={{ padding }}
          data-ir-kind="Card"
          data-ir-node-id={node.id}
        >
          {(typeof props.title === "string" || typeof props.subtitle === "string") && (
            <header className="v8-ir-card-header">
              {typeof props.title === "string" && <h4>{props.title}</h4>}
              {typeof props.subtitle === "string" && <p>{props.subtitle}</p>}
            </header>
          )}
          <div className="v8-ir-card-body">{children}</div>
        </section>
      );
    }

    case "Image": {
      const artifactRef = String(props.artifactRef ?? "artifact:unknown");
      const alt = String(props.alt ?? "Artifact image");
      const authorizedSrc = ctx.onResolveArtifact ? ctx.onResolveArtifact(artifactRef) : null;
      const fit = (props.fit as CSSProperties["objectFit"]) ?? "contain";
      const widthPx = typeof props.widthPx === "number" ? props.widthPx : undefined;
      const heightPx = typeof props.heightPx === "number" ? props.heightPx : undefined;
      return (
        <figure className="v8-ir-image-wrap" data-ir-kind="Image" data-ir-node-id={node.id}>
          {authorizedSrc ? (
            <img
              src={authorizedSrc}
              alt={alt}
              style={{
                maxWidth: "100%",
                width: widthPx ? `min(100%, ${widthPx}px)` : "auto",
                height: heightPx ? `min(220px, ${heightPx}px)` : "auto",
                objectFit: fit,
              }}
            />
          ) : (
            <div
              className="v8-ir-image-placeholder"
              role="img"
              aria-label={`${alt} (${artifactRef})`}
              style={{
                maxWidth: widthPx ? `${widthPx}px` : "100%",
                minHeight: heightPx ? `${Math.min(160, heightPx)}px` : "88px",
              }}
            >
              <span className="v8-ir-artifact-badge">{artifactRef}</span>
              <span className="v8-ir-image-alt">{alt}</span>
              <span className="v8-ir-muted">外部URL自動取得なし / 認可済み Artifact 参照のみ</span>
            </div>
          )}
        </figure>
      );
    }

    case "Badge": {
      const bound = props.binding ? resolveBinding(ctx.dataModel, props.binding) : undefined;
      const label = bound !== undefined ? String(bound) : String(props.label ?? "");
      const tone = typeof props.tone === "string" ? props.tone : "neutral";
      return (
        <span className={`v8-ir-badge v8-ir-badge-${tone}`} data-ir-kind="Badge" data-ir-node-id={node.id}>
          {label}
        </span>
      );
    }

    case "Progress": {
      const bound = props.binding ? resolveBinding(ctx.dataModel, props.binding) : undefined;
      const rawVal = typeof bound === "number" ? bound : typeof props.value === "number" ? props.value : 0;
      const max = typeof props.max === "number" && props.max > 0 ? props.max : 100;
      const indeterminate = Boolean(props.indeterminate);
      const pct = Math.max(0, Math.min(100, (rawVal / max) * 100));
      const label = typeof props.label === "string" ? props.label : undefined;
      return (
        <div className="v8-ir-progress" data-ir-kind="Progress" data-ir-node-id={node.id}>
          {label && (
            <div className="v8-ir-progress-head">
              <span>{label}</span>
              {!indeterminate && <span>{Math.round(pct)}%</span>}
            </div>
          )}
          <div
            className="v8-ir-progress-track"
            role="progressbar"
            aria-label={label ?? "進捗"}
            aria-valuemin={0}
            aria-valuemax={max}
            aria-valuenow={indeterminate ? undefined : rawVal}
          >
            <div
              className={`v8-ir-progress-fill ${indeterminate ? "indeterminate" : ""}`}
              style={{ width: indeterminate ? "40%" : `${pct}%` }}
            />
          </div>
        </div>
      );
    }

    case "Table":
      return <TableNodeView node={node} ctx={ctx} />;

    case "Chart":
      return <ChartNodeView node={node} ctx={ctx} />;

    case "Button": {
      const label = String(props.label ?? "Action");
      const actionId = typeof props.actionId === "string" ? props.actionId : undefined;
      const variant = typeof props.variant === "string" ? props.variant : "secondary";
      const disabled = Boolean(props.disabled);
      return (
        <button
          type="button"
          className={`v8-ir-btn v8-ir-btn-${variant}`}
          disabled={disabled}
          data-ir-kind="Button"
          data-ir-node-id={node.id}
          onClick={() => ctx.dispatchAction(actionId, {})}
        >
          {label}
        </button>
      );
    }

    case "Toggle": {
      const binding = typeof props.binding === "string" ? props.binding : undefined;
      const bound = binding ? resolveBinding(ctx.dataModel, binding) : undefined;
      const checked = typeof bound === "boolean" ? bound : Boolean(props.checked);
      const label = String(props.label ?? "");
      const disabled = Boolean(props.disabled);
      const actionId = typeof props.actionId === "string" ? props.actionId : undefined;
      return (
        <label className="v8-ir-toggle" data-ir-kind="Toggle" data-ir-node-id={node.id}>
          <input
            type="checkbox"
            checked={checked}
            disabled={disabled}
            onChange={(e) => {
              const next = e.target.checked;
              ctx.updateDataBinding(binding, next);
              ctx.dispatchAction(actionId, { checked: next });
            }}
          />
          <span>{label}</span>
        </label>
      );
    }

    case "Select": {
      const binding = typeof props.binding === "string" ? props.binding : undefined;
      const bound = binding ? resolveBinding(ctx.dataModel, binding) : undefined;
      const options = (props.options as Array<{ value: string; label: string }>) ?? [];
      const currentVal =
        typeof bound === "string"
          ? bound
          : typeof props.value === "string"
            ? props.value
            : (options[0]?.value ?? "");
      const label = String(props.label ?? "選択");
      const disabled = Boolean(props.disabled);
      const actionId = typeof props.actionId === "string" ? props.actionId : undefined;
      const selectId = `${ctx.surface.surfaceId}-${node.id}-select`;
      return (
        <label className="v8-ir-field" htmlFor={selectId} data-ir-kind="Select" data-ir-node-id={node.id}>
          <span className="v8-ir-field-label">{label}</span>
          <select
            id={selectId}
            className="v8-ir-input"
            value={currentVal}
            disabled={disabled}
            onChange={(e) => {
              const next = e.target.value;
              ctx.updateDataBinding(binding, next);
              ctx.dispatchAction(actionId, { value: next });
            }}
          >
            {options.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>
      );
    }

    case "TextInput":
      return <TextInputNodeView node={node} ctx={ctx} />;

    case "Form": {
      const title = typeof props.title === "string" ? props.title : undefined;
      const submitLabel = typeof props.submitLabel === "string" ? props.submitLabel : "送信";
      const actionId = typeof props.actionId === "string" ? props.actionId : undefined;
      const gap = SPACING_PX[String(props.gap ?? "sm")] ?? 8;
      return (
        <form
          className="v8-ir-form"
          style={{ gap }}
          data-ir-kind="Form"
          data-ir-node-id={node.id}
          onSubmit={(e) => {
            e.preventDefault();
            ctx.dispatchAction(actionId, { dataModel: ctx.dataModel });
          }}
        >
          {title && <h4 className="v8-ir-form-title">{title}</h4>}
          {children}
          <div className="v8-ir-form-submit-row">
            <button type="submit" className="v8-ir-btn v8-ir-btn-primary">
              {submitLabel}
            </button>
          </div>
        </form>
      );
    }

    case "Tabs":
      return <TabsNodeView node={node} ctx={ctx} />;

    case "Error": {
      const title = typeof props.title === "string" ? props.title : "エラー";
      const message = String(props.message ?? "");
      const code = typeof props.code === "string" ? props.code : null;
      const recoverable = props.recoverable !== false;
      return (
        <div
          className={`v8-ir-error ${recoverable ? "recoverable" : "fatal"}`}
          role="alert"
          data-ir-kind="Error"
          data-ir-node-id={node.id}
        >
          <div className="v8-ir-error-head">
            <strong>{title}</strong>
            {code && <code>{code}</code>}
          </div>
          <p>{message}</p>
        </div>
      );
    }

    default:
      return null;
  }
}

export default function SurfaceRenderer({
  rawSurface,
  safeMode = false,
  onActionIntent,
  onResolveArtifact,
  onValidationFailure,
  testId,
}: SurfaceRendererProps) {
  const validation = useMemo(() => {
    if (safeMode) {
      return {
        valid: false,
        rejectCode: "SAFE_MODE_ACTIVE",
        message: "Safe-Start モードのため動的サーフェスの描画を停止しました。",
        value: null,
        fallbackText: extractSafeFallbackText(rawSurface as string | Record<string, unknown>),
      };
    }
    const res = validateSurface(rawSurface as string | Record<string, unknown>);
    return {
      valid: res.valid,
      rejectCode: res.rejectCode,
      message: res.message,
      value: res.value,
      fallbackText: res.value?.fallbackText ?? extractSafeFallbackText(rawSurface as string | Record<string, unknown>),
    };
  }, [rawSurface, safeMode]);

  useEffect(() => {
    if (!validation.valid && validation.rejectCode && onValidationFailure) {
      onValidationFailure({
        code: validation.rejectCode,
        message: validation.message ?? "Surface validation failed",
      });
    }
  }, [validation.valid, validation.rejectCode, validation.message, onValidationFailure]);

  const surface = validation.value;
  const [dataModel, setDataModel] = useState<Record<string, unknown>>(
    () => (surface?.dataModel ? (JSON.parse(JSON.stringify(surface.dataModel)) as Record<string, unknown>) : {}),
  );

  useEffect(() => {
    setDataModel(
      surface?.dataModel ? (JSON.parse(JSON.stringify(surface.dataModel)) as Record<string, unknown>) : {},
    );
  }, [surface?.surfaceId, surface?.revision]);

  const seqRef = useRef(0);

  if (!validation.valid || !surface) {
    return (
      <div className="v8-surface-root" data-testid={testId ?? "surface-renderer"}>
        <SurfaceFallbackView
          code={validation.rejectCode ?? "INVALID_SURFACE"}
          message={validation.message ?? "Surface validation rejected"}
          fallbackText={validation.fallbackText}
        />
      </div>
    );
  }

  const nodeMap = new Map<string, UiNode>(surface.nodes.map((n) => [n.id, n]));
  const actionMap = new Map<string, UiAction>(surface.actions.map((a) => [a.id, a]));

  const ctx: RenderContext = {
    surface,
    nodeMap,
    actionMap,
    dataModel,
    updateDataBinding: (bindingPath, value) => {
      if (!bindingPath) return;
      setDataModel((prev) => setBindingValue(prev, bindingPath, value));
    },
    dispatchAction: (actionId, payload) => {
      if (!actionId || !onActionIntent) return;
      const act = actionMap.get(actionId);
      if (!act) return;
      seqRef.current += 1;
      const candidate: Record<string, unknown> = {
        surfaceId: surface.surfaceId,
        revision: surface.revision,
        actionId: act.id,
        kind: act.kind,
        idempotencyKey: `w1_${surface.surfaceId.slice(0, 24)}_${act.id.slice(0, 24)}_${seqRef.current}`,
        payload,
      };
      const intentRes = validateActionIntent(candidate);
      if (intentRes.valid && intentRes.value) {
        onActionIntent(intentRes.value);
      }
    },
    onResolveArtifact,
  };

  return (
    <div
      className="v8-surface-root"
      data-testid={testId ?? `surface-${surface.surfaceId}`}
      data-surface-id={surface.surfaceId}
      data-surface-revision={surface.revision}
    >
      <SurfaceErrorBoundary fallbackText={surface.fallbackText} surfaceId={surface.surfaceId}>
        {renderIrNode(surface.root, ctx)}
      </SurfaceErrorBoundary>
    </div>
  );
}
