import { FormEvent, useState } from "react";
import type {
  IntelligenceAnalysisResult,
  IntelligenceEntityMapping,
  IntelligenceRadarResult,
  IntelligenceReliabilityProfile,
  IntelligenceStatus,
} from "../api/client";

type Props = {
  status: IntelligenceStatus | null;
  analysis: IntelligenceAnalysisResult | null;
  mappings: IntelligenceEntityMapping[];
  reliabilityProfiles: IntelligenceReliabilityProfile[];
  radarResult: IntelligenceRadarResult | null;
  busy: boolean;
  onRefresh: () => Promise<boolean>;
  onAnalyze: (payload: {
    records: Array<Record<string, unknown>>;
    targetCurrency: string;
    minProfitMinor?: number;
  }) => Promise<boolean>;
  onOverrideMapping: (
    mappingId: string,
    expectedRevision: number,
    action: "MATCH" | "REJECT" | "SPLIT",
    reason: string,
    secondConfirmation: boolean,
  ) => Promise<boolean>;
  onRunRadar: (payload: {
    targetClasses: string[];
    regions: string[];
    maxRequests: number;
    maxCandidates: number;
    maxExplorationSlots: number;
    slots: Array<Record<string, unknown>>;
    recordsByQuery: Record<string, Array<Record<string, unknown>>>;
    referenceRecords: Array<Record<string, unknown>>;
  }) => Promise<boolean>;
};

const SAMPLE_RECORDS_JSON = JSON.stringify(
  [
    {
      source_id: "store_alpha",
      listing_id: "item-001",
      entity_kind: "product",
      title: "Model-X 256GB Black",
      extractor_revision: "v1",
      fetched_at: "2026-11-30T10:00:00Z",
      observed_at: "2026-11-30T10:00:00Z",
      evidence_ref: {
        evidence_id: "ev-alpha-1",
        source_id: "store_alpha",
        fetched_at: "2026-11-30T10:00:00Z",
        source_url_sanitized: "https://example.invalid/alpha/item-001",
      },
      currency: "JPY",
      price_minor: 40000,
      price_exponent: 0,
      price_role: "purchase_offer",
      condition: "NEW",
      bundle_count: 1,
      region: "JP",
      attributes: { brand: "Acme", mpn: "MX-256", capacity: "256GB", gtin: "4901234567894" },
    },
    {
      source_id: "buyback_beta",
      listing_id: "quote-001",
      entity_kind: "product",
      title: "Acme MX-256 256GB",
      extractor_revision: "v1",
      fetched_at: "2026-11-30T10:05:00Z",
      observed_at: "2026-11-30T10:05:00Z",
      evidence_ref: {
        evidence_id: "ev-beta-1",
        source_id: "buyback_beta",
        fetched_at: "2026-11-30T10:05:00Z",
        source_url_sanitized: "https://example.invalid/beta/quote-001",
      },
      currency: "JPY",
      price_minor: 45000,
      price_exponent: 0,
      price_role: "buyback_quote",
      condition: "NEW",
      bundle_count: 1,
      region: "JP",
      attributes: { brand: "Acme", mpn: "MX-256", capacity: "256GB", gtin: "4901234567894" },
    },
  ],
  null,
  2,
);

export default function IntelligencePanel({
  status,
  analysis,
  mappings,
  reliabilityProfiles,
  radarResult,
  busy,
  onRefresh,
  onAnalyze,
  onOverrideMapping,
  onRunRadar,
}: Props) {
  const [recordsJson, setRecordsJson] = useState(SAMPLE_RECORDS_JSON);
  const [targetCurrency, setTargetCurrency] = useState("JPY");
  const [minProfit, setMinProfit] = useState("3000");
  const [overrideReason, setOverrideReason] = useState("manual review confirmation");
  const [secondConfirm, setSecondConfirm] = useState(false);
  const [radarQuery, setRadarQuery] = useState("exploration-deals");
  const [radarRegion, setRadarRegion] = useState("JP");
  const [radarMaxCandidates, setRadarMaxCandidates] = useState("50");
  const [localError, setLocalError] = useState<string | null>(null);

  async function handleAnalyze(e: FormEvent) {
    e.preventDefault();
    setLocalError(null);
    let parsed: unknown;
    try {
      parsed = JSON.parse(recordsJson);
    } catch {
      setLocalError("Records JSON の構文が不正です。");
      return;
    }
    if (!Array.isArray(parsed) || parsed.length === 0) {
      setLocalError("Records JSON は1件以上の配列である必要があります。");
      return;
    }
    const minP = minProfit.trim() ? Number.parseInt(minProfit.trim(), 10) : undefined;
    await onAnalyze({
      records: parsed as Array<Record<string, unknown>>,
      targetCurrency: targetCurrency.trim().toUpperCase() || "JPY",
      minProfitMinor: Number.isFinite(minP) ? minP : undefined,
    });
  }

  async function handleRadar(e: FormEvent) {
    e.preventDefault();
    setLocalError(null);
    let parsed: Array<Record<string, unknown>> = [];
    try {
      const p = JSON.parse(recordsJson);
      if (Array.isArray(p)) parsed = p as Array<Record<string, unknown>>;
    } catch {
      setLocalError("Radar 入力用 Records JSON が不正です。");
      return;
    }
    const q = radarQuery.trim() || "exploration-deals";
    const reg = radarRegion.trim().toUpperCase() || "JP";
    const maxCand = Math.max(1, Math.min(500, Number.parseInt(radarMaxCandidates, 10) || 50));
    await onRunRadar({
      targetClasses: ["product"],
      regions: [reg],
      maxRequests: 5,
      maxCandidates: maxCand,
      maxExplorationSlots: 2,
      slots: [
        {
          providerId: "search_feed",
          strategy: "search_expansion",
          query: q,
          region: reg,
          category: "general",
          entityKind: "product",
          isExploration: true,
          admission: "ALLOWED",
        },
      ],
      recordsByQuery: { [q]: parsed.slice(0, 1) },
      referenceRecords: parsed.slice(1, 2),
    });
  }

  const payload = analysis?.payload;

  return (
    <div className="panel-grid" data-testid="intelligence-panel">
      <div className="panel">
        <div className="panel-header-row">
          <h2>Intelligence Foundation（Entity / Reliability / Trend / Risk / Radar）</h2>
          <button type="button" onClick={() => void onRefresh()} disabled={busy}>
            状態を再読込
          </button>
        </div>
        <p className="muted">
          Status: {status ? (status.enabled ? `ENABLED (${status.profile})` : `DISABLED (${status.reason})`) : "未読込"}
          {" · "}prodReady={String(status?.productionReady ?? false)}
          {" · "}autoPurchase={String(status?.autoPurchaseEnabled ?? false)}
          {" · "}autoWatch={String(status?.autoWatchEnabled ?? false)}
        </p>
        {localError && <p className="error-text">{localError}</p>}

        <form onSubmit={(e) => void handleAnalyze(e)} className="stack-form">
          <label>
            対象通貨
            <input value={targetCurrency} onChange={(e) => setTargetCurrency(e.target.value)} maxLength={3} />
          </label>
          <label>
            最小利益目標（minor units, 例: JPY=3000）
            <input value={minProfit} onChange={(e) => setMinProfit(e.target.value)} />
          </label>
          <label>
            SourceRecords JSON（非信頼入力として型検証）
            <textarea rows={8} value={recordsJson} onChange={(e) => setRecordsJson(e.target.value)} />
          </label>
          <button type="submit" disabled={busy}>
            分析・比較を実行（読み取り専用）
          </button>
        </form>
      </div>

      {payload && (
        <div className="panel">
          <h3>分析結果 ({analysis?.assessmentId})</h3>
          {payload.unverifiedInput ? (
            <div className="banner banner-error">
              未検証入力 (USER_PROVIDED): DB上の検証済み取得 (SERVER_FETCH/SERVER_BROWSER + Locator検証) を欠くレコードを含むため、確定利益・信頼度実績には昇格されません。
            </div>
          ) : (
            <div className="banner banner-info">
              検証済み取得 (VERIFIED_ACQUISITION): 全入力がDB検証済みアーティファクトとバイト位置に紐づいています。
            </div>
          )}

          <h4>Entity Resolution（未校正スコアは真の確率と表記しません）</h4>
          <ul className="compact-list">
            {payload.comparisons.map((c) => (
              <li key={c.pairKey}>
                <strong>{c.decision}</strong> [{c.entityKind}] ({c.leftKey} ↔ {c.rightKey}) score={c.scoreBps}bps (
                {c.confidenceLabel})
                {c.features &&
                  ` · features=${Object.entries(c.features)
                    .map(([k, v]) => `${k}:${String(v)}`)
                    .join(",")}`}
                {c.vetoCodes.length > 0 && ` · vetoes=${c.vetoCodes.join(",")}`}
                {c.reasons.length > 0 && ` · reasons=${c.reasons.join(",")}`}
              </li>
            ))}
          </ul>

          <h4>Decision &amp; Risk（整数演算・UNKNOWN非0伝播）</h4>
          <ul className="compact-list">
            {payload.decisionRisks.map((d) => (
              <li key={d.scenarioId}>
                <div>
                  <strong>{d.status}</strong> ({d.quality}) {d.currency}: netPnl worst=
                  {d.netPnl.worstMinor ?? "UNKNOWN"} / base={d.netPnl.baseMinor ?? "UNKNOWN"} / best=
                  {d.netPnl.bestMinor ?? "UNKNOWN"} · minProfitConfirmed={String(d.meetsMinProfitConfirmed)}
                  {d.computedAt ? ` · computedAt=${d.computedAt}` : ""}
                </div>
                {d.totalCost && d.grossRevenue && (
                  <div className="muted">
                    totalCost(w/b/best)={d.totalCost.worstMinor ?? "UNKNOWN"}/
                    {d.totalCost.baseMinor ?? "UNKNOWN"}/{d.totalCost.bestMinor ?? "UNKNOWN"} · grossRev(w/b/best)=
                    {d.grossRevenue.worstMinor ?? "UNKNOWN"}/{d.grossRevenue.baseMinor ?? "UNKNOWN"}/
                    {d.grossRevenue.bestMinor ?? "UNKNOWN"}
                  </div>
                )}
                {(d.unknownFactors.length > 0 || d.conditionFailures.length > 0) && (
                  <div className="error-text">
                    {d.unknownFactors.length > 0 && `unknown/unverified=${d.unknownFactors.join(", ")}`}
                    {d.unknownFactors.length > 0 && d.conditionFailures.length > 0 && " · "}
                    {d.conditionFailures.length > 0 && `failures=${d.conditionFailures.join(", ")}`}
                  </div>
                )}
                {d.breakdown && d.breakdown.length > 0 && (
                  <div className="muted">
                    内訳:{" "}
                    {d.breakdown
                      .map(
                        (b) =>
                          `${b.kind}(${b.quality})=${b.convertedMinor ?? "UNKNOWN"} ${b.currency}${
                            b.note ? ` [${b.note}]` : ""
                          }`,
                      )
                      .join(" | ")}
                  </div>
                )}
                {d.evidenceRefs && d.evidenceRefs.length > 0 && (
                  <div className="muted">
                    証拠:{" "}
                    {d.evidenceRefs
                      .map((ev) => {
                        const loc = ev.locator ? JSON.stringify(ev.locator) : "locator=none";
                        return `${ev.source_id} (${ev.source_url_sanitized ?? "no-url"}) fetched=${ev.fetched_at}${
                          ev.observed_at ? ` observed=${ev.observed_at}` : ""
                        }${ev.valid_until ? ` validUntil=${ev.valid_until}` : ""}${
                          ev.artifact_id ? ` artifact=${ev.artifact_id}` : ""
                        } ${loc}`;
                      })
                      .join(" || ")}
                  </div>
                )}
              </li>
            ))}
          </ul>

          {payload.trendAssessments.length > 0 && (
            <>
              <h4>Trend Fusion（相関/観測変化のみ・因果主張なし）</h4>
              <ul className="compact-list">
                {payload.trendAssessments.map((t) => (
                  <li key={t.scopeKey}>
                    <strong>{t.status}</strong> {t.metric ?? "price"} dir={t.direction}
                    {t.changeRatio !== undefined && t.changeRatio !== null ? ` diffRatio=${t.changeRatio}` : ""} ·
                    coverage={t.coverageRatio} · indepClusters={t.independentOriginClusters} ({t.independence})
                    {t.windowStart && t.windowEnd ? ` · window=${t.windowStart}..${t.windowEnd}` : ""}
                    {t.warnings && t.warnings.length > 0 ? ` · warnings=${t.warnings.join(",")}` : ""} ·{" "}
                    {t.causalityClaim}
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}

      <div className="panel">
        <h3>Entity Mapping Review / Override / Split</h3>
        <div className="row-actions">
          <label>
            理由
            <input value={overrideReason} onChange={(e) => setOverrideReason(e.target.value)} />
          </label>
          <label className="inline-check">
            <input
              type="checkbox"
              checked={secondConfirm}
              onChange={(e) => setSecondConfirm(e.target.checked)}
            />
            二段確認（REVIEW / Veto 上書き時に必須）
          </label>
        </div>
        {mappings.length === 0 ? (
          <p className="muted">登録済みマッピングはありません。</p>
        ) : (
          <ul className="compact-list">
            {mappings.map((m) => (
              <li key={m.mapping_id}>
                <code>{m.canonical_entity_id}</code> rev={m.revision} [{m.status}] <strong>{m.decision}</strong> (
                {m.member_record_keys.join(" ↔ ")})
                {m.status === "ACTIVE" && (
                  <span className="row-actions">
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void onOverrideMapping(m.mapping_id, m.revision, "MATCH", overrideReason, secondConfirm)
                      }
                    >
                      MATCH確定
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void onOverrideMapping(m.mapping_id, m.revision, "REJECT", overrideReason, secondConfirm)
                      }
                    >
                      REJECT
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void onOverrideMapping(m.mapping_id, m.revision, "SPLIT", overrideReason, secondConfirm)
                      }
                    >
                      SPLIT（下流STALE化）
                    </button>
                  </span>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="panel">
        <h3>Source Reliability Profiles（取得成功と真偽を分離）</h3>
        {reliabilityProfiles.length === 0 ? (
          <p className="muted">Reliability 履歴はまだありません。</p>
        ) : (
          <ul className="compact-list">
            {reliabilityProfiles.map((p) => (
              <li key={p.sourceKeyDigest}>
                <strong>{p.sourceKey.provider_id}</strong> [{p.status}] attempts={p.attempts} avail=
                {p.availabilityRate ?? "UNKNOWN"} corroboration={p.corroborationStatus} clusters=
                {p.independentOriginClusters} admission={p.admission}
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="panel">
        <h3>Opportunity Radar（有限探索・自動購入/通知/Watch登録なし）</h3>
        <form onSubmit={(e) => void handleRadar(e)} className="stack-form">
          <label>
            探索クエリ
            <input value={radarQuery} onChange={(e) => setRadarQuery(e.target.value)} />
          </label>
          <label>
            地域
            <input value={radarRegion} onChange={(e) => setRadarRegion(e.target.value)} maxLength={8} />
          </label>
          <label>
            候補上限
            <input value={radarMaxCandidates} onChange={(e) => setRadarMaxCandidates(e.target.value)} />
          </label>
          <button type="submit" disabled={busy}>
            DiscoveryPlan を実行
          </button>
        </form>
        {radarResult && (
          <div className="stack-box">
            <p>
              Plan <code>{radarResult.planId}</code>: <strong>{radarResult.outcome.status}</strong> · coverage=
              {radarResult.outcome.coverageRatio} · verified={radarResult.outcome.verifiedOpportunities.length} ·
              review={radarResult.outcome.needsReview.length} · excluded={radarResult.outcome.excludedCandidates.length}
            </p>
            <p className="muted">
              autoPurchase={String(radarResult.outcome.autoPurchaseExecuted)} · autoNotify=
              {String(radarResult.outcome.autoNotifyExecuted)} · autoWatch=
              {String(radarResult.outcome.autoWatchRegistered)}
            </p>
          </div>
        )}
      </div>
    </div>
  );
}
