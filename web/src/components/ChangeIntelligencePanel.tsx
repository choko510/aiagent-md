import { FormEvent, useState } from "react";
import type {
  WatchChangeDetail,
  WatchChangePreviewResponse,
  WatchItem,
} from "../api/client";

type Props = {
  authenticated: boolean;
  busy: boolean;
  watches: WatchItem[];
  detail: WatchChangeDetail | null;
  preview: WatchChangePreviewResponse | null;
  disabledReason: string | null;
  onLoadDetail: (watchId: string) => Promise<boolean>;
  onPreviewChange: (watchId: string, payload: Record<string, unknown>) => Promise<boolean>;
  onRebaseline: (
    watchId: string,
    expectedVersion: number,
    payload: Record<string, unknown>,
  ) => Promise<boolean>;
};

function formatFieldSummary(val: Record<string, unknown> | null): string {
  if (!val) return "-";
  const kind = String(val.kind ?? "");
  if (kind === "money") {
    return `${String(val.minorUnits ?? "-")} ${String(val.currency ?? "")} (${String(val.taxMode ?? "unknown")})`;
  }
  if (kind === "stock") {
    return `${String(val.availability ?? "unknown")}${val.quantity != null ? ` (${String(val.quantity)})` : ""}`;
  }
  if (kind === "validity_period") {
    return `${String(val.validFrom ?? "?")} .. ${String(val.validUntil ?? "?")}`;
  }
  if (kind === "article") {
    return String(val.title || val.normalizedText || val.contentDigest || "-");
  }
  if (kind === "identifier") {
    return String(val.value ?? "-");
  }
  return JSON.stringify(val);
}

export default function ChangeIntelligencePanel({
  authenticated,
  busy,
  watches,
  detail,
  preview,
  disabledReason,
  onLoadDetail,
  onPreviewChange,
  onRebaseline,
}: Props) {
  const [selectedWatchId, setSelectedWatchId] = useState("");
  const [statusVal, setStatusVal] = useState<"ok" | "not_modified" | "unavailable" | "unauthorized" | "stale" | "extraction_failed">("ok");
  const [currency, setCurrency] = useState("JPY");
  const [condition, setCondition] = useState("new|tax:included");
  const [locale, setLocale] = useState("ja-JP");
  const [region, setRegion] = useState("JP");
  const [extractorRevision, setExtractorRevision] = useState("v1");
  const [priceMinor, setPriceMinor] = useState("8000");
  const [stockAvail, setStockAvail] = useState<"available" | "unavailable" | "unknown">("available");
  const [direction, setDirection] = useState<"any" | "down" | "up">("any");
  const [minAbsDelta, setMinAbsDelta] = useState("1");
  const [minRelBps, setMinRelBps] = useState("0");
  const [confirmRebaseline, setConfirmRebaseline] = useState(false);

  const activeWatchId = selectedWatchId || detail?.watch.watchId || watches[0]?.watchId || "";
  const activeBaseline = detail?.series[0] ?? null;
  const expectedVersion = activeBaseline?.version ?? 0;

  function buildPayload(includeConsent: boolean): Record<string, unknown> {
    const fields: Array<Record<string, unknown>> = [];
    if (statusVal === "ok") {
      if (priceMinor.trim() !== "") {
        fields.push({
          fieldPath: "price.current",
          kind: "price",
          status: "valid",
          sourceLocator: "ui:manual-preview",
          confidence: "verified_extraction",
          value: {
            kind: "money",
            minorUnits: priceMinor.trim(),
            currency: currency.trim().toUpperCase() || "JPY",
            taxMode: "included",
          },
        });
      }
      fields.push({
        fieldPath: "stock.availability",
        kind: "stock",
        status: "valid",
        sourceLocator: "ui:manual-preview",
        confidence: "verified_extraction",
        value: {
          kind: "stock",
          availability: stockAvail,
        },
      });
    }
    return {
      status: statusVal,
      currency: currency.trim().toUpperCase() || "JPY",
      condition: condition.trim() || "default",
      locale: locale.trim() || "ja-JP",
      region: region.trim() || "JP",
      extractorRevision: extractorRevision.trim() || "v1",
      fields,
      policy: {
        direction,
        minAbsDeltaMinorUnits: Number(minAbsDelta) || 0,
        minRelBps: Number(minRelBps) || 0,
      },
      ...(includeConsent ? { confirmRebaseline: true } : {}),
    };
  }

  async function handlePreview(e: FormEvent) {
    e.preventDefault();
    if (!activeWatchId) return;
    await onPreviewChange(activeWatchId, buildPayload(false));
  }

  async function handleRebaseline() {
    if (!activeWatchId || !confirmRebaseline) return;
    const ok = await onRebaseline(activeWatchId, expectedVersion, buildPayload(true));
    if (ok) {
      setConfirmRebaseline(false);
    }
  }

  return (
    <div className="console" data-testid="change-intelligence-panel">
      <div className="panel">
        <h2>Change Intelligence（変化検知・差分詳細 / Preview / Rebaseline）</h2>
        <p className="muted">
          型付き値・シリーズ一致・鮮度を検証し、誤検知や失敗値の0円換算を防ぎます。
        </p>

        {disabledReason && (
          <div className="preview-box" role="status" data-testid="change-intelligence-disabled">
            Change Intelligence API は現在無効です ({disabledReason})。有効化には{" "}
            <code>AIAGENT_CHANGE_INTELLIGENCE_ENABLED=1</code> が必要です。
          </div>
        )}

        <div className="inline-form">
          <select
            value={activeWatchId}
            onChange={(e) => setSelectedWatchId(e.target.value)}
            aria-label="変化詳細対象Watch"
          >
            <option value="">-- Watch を選択 --</option>
            {watches.map((w) => (
              <option key={w.watchId} value={w.watchId}>
                {w.watchId} ({w.timezoneId} / {w.active ? "active" : "paused"})
              </option>
            ))}
          </select>
          <button
            type="button"
            disabled={!authenticated || busy || !activeWatchId}
            onClick={() => activeWatchId && void onLoadDetail(activeWatchId)}
          >
            変化詳細を読込
          </button>
        </div>

        {detail && (
          <div className="preview-box" data-testid="change-watch-detail">
            <div>
              <strong>Watch:</strong> {detail.watch.watchId} (rev {detail.watch.revision},{" "}
              {detail.watch.lifecycleState ?? (detail.watch.active ? "稼働中" : "停止中")}) / 次回実行:{" "}
              {detail.watch.nextRunUtc ?? "なし"}
            </div>
            <div className="muted">
              配信配線: {detail.autoWatchDispatchWired ? "自動Watch稼働中" : "プレビュー/再設定のみ"} (
              {detail.mode ?? "preview_and_rebaseline_only"}
              {detail.watchDispatchReason ? ` / ${detail.watchDispatchReason}` : ""}
              {detail.watchDispatchLastError ? ` / ${detail.watchDispatchLastError}` : ""})
              {" · "}profile={detail.watch.profileCode ?? "default"}
              {" · "}autoDispatch={String(Boolean(detail.watch.autoDispatchEnabled))}
              {detail.watch.targetUrl ? ` · URL=${detail.watch.targetUrl}` : ""}
              {detail.watch.notificationBindingIds && detail.watch.notificationBindingIds.length > 0
                ? ` · bindings=${detail.watch.notificationBindingIds.length}件`
                : ""}
            </div>
            <div>
              <strong>最終成功観測:</strong>{" "}
              {detail.lastSuccessfulObservation
                ? `${detail.lastSuccessfulObservation.observedAt ?? detail.lastSuccessfulObservation.evaluatedAt} (${detail.lastSuccessfulObservation.outcome}) / 公開時刻=${detail.lastSuccessfulObservation.sourceAt ?? "不明"}`
                : "未観測"}
            </div>
            <div>
              <strong>最終失敗 / 鮮度低下:</strong>{" "}
              {detail.lastFailedCheck
                ? `${detail.lastFailedCheck.evaluatedAt} (${detail.lastFailedCheck.outcome}: ${detail.lastFailedCheck.errorCode ?? detail.lastFailedCheck.reasonCodes.join(", ")})`
                : "なし"}
            </div>

            {activeBaseline && (
              <div>
                <strong>現在 Baseline v{activeBaseline.version}:</strong>{" "}
                通貨={activeBaseline.seriesKey.currency} / 条件={activeBaseline.seriesKey.condition} /
                地域={activeBaseline.seriesKey.region} / Locale={activeBaseline.seriesKey.locale} /
                抽出器={activeBaseline.seriesKey.extractorRevision}
                <ul className="compact-list">
                  {Object.entries(activeBaseline.fields).map(([path, f]) => (
                    <li key={path}>
                      <code>{path}</code>:{" "}
                      {formatFieldSummary((f.value as Record<string, unknown> | null) ?? null)}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {detail.latestDecision && (
              <div>
                <strong>最新判定 ({detail.latestDecision.outcome}):</strong>{" "}
                鮮度={detail.latestDecision.freshnessStatus} / 通知={detail.latestDecision.shouldNotify ? "あり" : "なし"} /
                理由={detail.latestDecision.reasonCodes.join(", ") || "-"}
                {detail.latestDecision.evidenceRefs.length > 0 && (
                  <span> / 根拠={detail.latestDecision.evidenceRefs.join(", ")}</span>
                )}
                {detail.latestDecision.changedFields.length > 0 && (
                  <ul className="compact-list">
                    {detail.latestDecision.changedFields.map((d) => (
                      <li key={d.fieldPath}>
                        <code>{d.fieldPath}</code> [{d.classification}]: 前値={formatFieldSummary(d.before)} → 現在値=
                        {formatFieldSummary(d.after)}
                        {d.deltaMinorUnits != null ? ` (差分 ${d.deltaMinorUnits})` : ""}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}

            {detail.notifications.length > 0 && (
              <div>
                <strong>通知履歴 ({detail.notifications.length}件):</strong>
                <ul className="compact-list">
                  {detail.notifications.map((n) => (
                    <li key={n.id}>
                      [{n.status}] {n.title} — {n.summaryText} ({n.createdAt})
                      {n.semanticEventKey ? ` · key=${n.semanticEventKey}` : ""}
                      {n.lastErrorCode ? ` · reason=${n.lastErrorCode}` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}

        <form onSubmit={(e) => void handlePreview(e)} className="stack-form">
          <h3>Preview（通知送信なし）/ 手動 Rebaseline</h3>
          <div className="inline-form">
            <select
              value={statusVal}
              onChange={(e) => setStatusVal(e.target.value as typeof statusVal)}
              aria-label="観測ステータス"
            >
              <option value="ok">ok</option>
              <option value="not_modified">not_modified (304)</option>
              <option value="unavailable">unavailable</option>
              <option value="unauthorized">unauthorized</option>
              <option value="stale">stale</option>
              <option value="extraction_failed">extraction_failed</option>
            </select>
            <input
              type="text"
              value={priceMinor}
              onChange={(e) => setPriceMinor(e.target.value)}
              placeholder="価格 minorUnits (例: 8000)"
              aria-label="Preview価格"
            />
            <input
              type="text"
              value={currency}
              onChange={(e) => setCurrency(e.target.value)}
              placeholder="通貨 (JPY)"
              aria-label="Preview通貨"
            />
            <select
              value={stockAvail}
              onChange={(e) => setStockAvail(e.target.value as typeof stockAvail)}
              aria-label="Preview在庫"
            >
              <option value="available">available</option>
              <option value="unavailable">unavailable</option>
              <option value="unknown">unknown</option>
            </select>
          </div>
          <div className="inline-form">
            <input
              type="text"
              value={condition}
              onChange={(e) => setCondition(e.target.value)}
              placeholder="条件 (new|tax:included)"
              aria-label="Preview条件"
            />
            <input
              type="text"
              value={locale}
              onChange={(e) => setLocale(e.target.value)}
              placeholder="Locale (ja-JP)"
              aria-label="Previewロケール"
            />
            <input
              type="text"
              value={region}
              onChange={(e) => setRegion(e.target.value)}
              placeholder="Region (JP)"
              aria-label="Previewリージョン"
            />
            <input
              type="text"
              value={extractorRevision}
              onChange={(e) => setExtractorRevision(e.target.value)}
              placeholder="抽出器Rev (v1)"
              aria-label="Preview抽出器リビジョン"
            />
          </div>
          <div className="inline-form">
            <select
              value={direction}
              onChange={(e) => setDirection(e.target.value as typeof direction)}
              aria-label="閾値方向"
            >
              <option value="any">方向: any</option>
              <option value="down">方向: down</option>
              <option value="up">方向: up</option>
            </select>
            <input
              type="number"
              min={0}
              value={minAbsDelta}
              onChange={(e) => setMinAbsDelta(e.target.value)}
              placeholder="最小絶対差"
              aria-label="最小絶対差"
            />
            <input
              type="number"
              min={0}
              value={minRelBps}
              onChange={(e) => setMinRelBps(e.target.value)}
              placeholder="最小相対差(bps)"
              aria-label="最小相対差bps"
            />
          </div>
          <div className="inline-form">
            <button type="submit" disabled={!authenticated || busy || !activeWatchId}>
              Preview 実行（通知なし）
            </button>
            <label>
              <input
                type="checkbox"
                checked={confirmRebaseline}
                onChange={(e) => setConfirmRebaseline(e.target.checked)}
              />
              手動 Rebaseline に同意 (If-Match v{expectedVersion})
            </label>
            <button
              type="button"
              disabled={!authenticated || busy || !activeWatchId || !confirmRebaseline}
              onClick={() => void handleRebaseline()}
            >
              Rebaseline 確定
            </button>
          </div>
        </form>

        {preview && (
          <div className="preview-box" data-testid="change-preview-result">
            <strong>Preview 結果 (発火通知数: {preview.emittedNotifications}):</strong>{" "}
            outcome=<code>{preview.decision.outcome}</code> / shouldNotify=
            <code>{String(preview.decision.shouldNotify)}</code> / 理由=
            {preview.decision.reasonCodes.join(", ") || "-"}
            {preview.decision.changedFields.length > 0 && (
              <ul className="compact-list">
                {preview.decision.changedFields.map((d) => (
                  <li key={d.fieldPath}>
                    <code>{d.fieldPath}</code> ({d.classification}): {formatFieldSummary(d.before)} →{" "}
                    {formatFieldSummary(d.after)}
                    {d.deltaMinorUnits != null ? ` [delta=${d.deltaMinorUnits}]` : ""}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
