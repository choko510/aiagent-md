import { FormEvent, useCallback, useEffect, useState } from "react";
import {
  ApiClientError,
  type WebExtractionArtifact,
  type WebExtractionCapabilities,
  type WebExtractionResult,
} from "../api/client";

type Props = {
  authenticated: boolean;
  apiFetch: <T>(path: string, init?: RequestInit) => Promise<T>;
};

type FieldDiff = {
  key: string;
  prevValue: string;
  currValue: string;
  prevState: string;
  currState: string;
};

function computeFieldDiffs(prev: WebExtractionResult | null, curr: WebExtractionResult | null): FieldDiff[] {
  if (!prev || !curr) return [];
  const prevMap = new Map(prev.fields.map((f) => [`${f.fieldKey}:${f.role}:${f.sourceLayer}`, f]));
  const currMap = new Map(curr.fields.map((f) => [`${f.fieldKey}:${f.role}:${f.sourceLayer}`, f]));
  const allKeys = new Set([...prevMap.keys(), ...currMap.keys()]);
  const diffs: FieldDiff[] = [];
  for (const k of allKeys) {
    const p = prevMap.get(k);
    const c = currMap.get(k);
    const pv = p ? (p.normalizedValue === null ? "UNKNOWN" : String(p.normalizedValue)) : "(absent)";
    const cv = c ? (c.normalizedValue === null ? "UNKNOWN" : String(c.normalizedValue)) : "(absent)";
    const ps = p ? p.valueState : "absent";
    const cs = c ? c.valueState : "absent";
    if (pv !== cv || ps !== cs) {
      diffs.push({ key: k, prevValue: pv, currValue: cv, prevState: ps, currState: cs });
    }
  }
  return diffs;
}

export default function ExtractionPreviewPanel({ authenticated, apiFetch }: Props) {
  const [caps, setCaps] = useState<WebExtractionCapabilities | null>(null);
  const [artifacts, setArtifacts] = useState<WebExtractionArtifact[]>([]);
  const [selectedArtifactId, setSelectedArtifactId] = useState<string>("");
  const [baseUrl, setBaseUrl] = useState("https://shop.example.test/item/1");
  const [statusCode, setStatusCode] = useState("200");
  const [htmlInput, setHtmlInput] = useState(
    '<html lang="ja"><body><h1 class="title">Demo Item</h1><span class="price">1,980円 (税込)</span><span class="shipping">送料 500円</span></body></html>',
  );
  const [selectorKind, setSelectorKind] = useState<"css" | "xpath">("css");
  const [selectorExpr, setSelectorExpr] = useState("");
  const [previousResult, setPreviousResult] = useState<WebExtractionResult | null>(null);
  const [result, setResult] = useState<WebExtractionResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  const loadCapabilitiesAndArtifacts = useCallback(async () => {
    try {
      const c = await apiFetch<WebExtractionCapabilities>("/v1/web-extraction/capabilities");
      setCaps(c);
      if (authenticated && c.enabled) {
        const list = await apiFetch<{ artifacts: WebExtractionArtifact[] }>("/v1/web-extraction/artifacts");
        setArtifacts(list.artifacts);
        if (list.artifacts.length > 0 && !selectedArtifactId) {
          setSelectedArtifactId(list.artifacts[0].artifactId);
        }
      }
    } catch (err) {
      setErrMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    }
  }, [apiFetch, authenticated, selectedArtifactId]);

  useEffect(() => {
    void loadCapabilitiesAndArtifacts();
  }, [loadCapabilitiesAndArtifacts]);

  async function handleAdmitArtifact(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErrMsg(null);
    try {
      const admitted = await apiFetch<WebExtractionArtifact>("/v1/web-extraction/artifacts", {
        method: "POST",
        body: JSON.stringify({
          baseUrl: baseUrl.trim(),
          statusCode: Number(statusCode) || 200,
          contentType: "text/html; charset=utf-8",
          html: htmlInput,
          sourceKind: "stored_artifact",
        }),
      });
      setSelectedArtifactId(admitted.artifactId);
      const list = await apiFetch<{ artifacts: WebExtractionArtifact[] }>("/v1/web-extraction/artifacts");
      setArtifacts(list.artifacts);
    } catch (err) {
      setErrMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleExtract() {
    if (!selectedArtifactId) return;
    setBusy(true);
    setErrMsg(null);
    try {
      const selectors = selectorExpr.trim()
        ? [{ kind: selectorKind, selector: selectorExpr.trim(), fieldKey: "custom_selector", role: "general" }]
        : [];
      const res = await apiFetch<WebExtractionResult>(
        `/v1/web-extraction/artifacts/${encodeURIComponent(selectedArtifactId)}/extract`,
        {
          method: "POST",
          body: JSON.stringify({ selectors }),
        },
      );
      if (result) {
        setPreviousResult(result);
      }
      setResult(res);
    } catch (err) {
      setErrMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  const diffs = computeFieldDiffs(previousResult, result);

  return (
    <div className="console-grid" data-testid="extraction-preview-panel">
      <div className="panel">
        <h2>Web Extraction Engine (Offline Worker)</h2>
        {caps && (
          <p className="muted">
            状態: <strong>{caps.enabled ? "有効" : `無効 (${caps.reason})`}</strong> · 隔離:{" "}
            <code>{caps.isolation}</code> · {caps.parserName}@{caps.parserVersion} · retentionGc=
            {String(caps.retentionGcWired ?? false)} · encryptedAtRest={String(caps.encryptionConfigured ?? false)}
          </p>
        )}
        {errMsg && <div className="banner banner-error">{errMsg}</div>}

        <form onSubmit={(e) => void handleAdmitArtifact(e)} className="stack-form">
          <input
            type="text"
            value={baseUrl}
            onChange={(e) => setBaseUrl(e.target.value)}
            placeholder="Provenance URL (取得は行いません)"
            aria-label="Provenance URL"
          />
          <input
            type="number"
            value={statusCode}
            onChange={(e) => setStatusCode(e.target.value)}
            min={100}
            max={599}
            aria-label="HTTPステータスコード"
          />
          <textarea
            rows={5}
            value={htmlInput}
            onChange={(e) => setHtmlInput(e.target.value)}
            placeholder="取得済みHTMLスナップショット"
            aria-label="HTMLスナップショット"
          />
          <button type="submit" disabled={!authenticated || busy || !caps?.enabled}>
            HTML Artifact 登録
          </button>
        </form>

        <h3>登録済み Web Artifacts ({artifacts.length})</h3>
        <ul className="compact-list">
          {artifacts.map((a) => (
            <li key={a.artifactId}>
              <button
                type="button"
                className={selectedArtifactId === a.artifactId ? "chip chip-active" : "chip"}
                onClick={() => setSelectedArtifactId(a.artifactId)}
              >
                {a.artifactId.slice(0, 8)} · {a.provenanceKind ?? a.sourceKind} · HTTP {a.statusCode} ·{" "}
                {a.sourceDigest.slice(0, 12)} · fetched={a.fetchedAt} · {a.baseUrl}
                {a.expiresAt ? ` · exp=${a.expiresAt}` : ""}
              </button>
            </li>
          ))}
        </ul>
      </div>

      <div className="panel">
        <h2>構造化抽出結果 (UNTRUSTED DATA)</h2>
        <div className="inline-form">
          <select
            value={selectorKind}
            onChange={(e) => setSelectorKind(e.target.value as "css" | "xpath")}
            aria-label="Selector種別"
          >
            <option value="css">CSS</option>
            <option value="xpath">XPath</option>
          </select>
          <input
            type="text"
            value={selectorExpr}
            onChange={(e) => setSelectorExpr(e.target.value)}
            placeholder="任意の CSS / XPath セレクタ"
            aria-label="Selector式"
          />
          <button
            type="button"
            disabled={!authenticated || busy || !selectedArtifactId || !caps?.enabled}
            onClick={() => void handleExtract()}
          >
            オフライン抽出実行
          </button>
        </div>

        {!result ? (
          <p className="muted">Artifact を登録・選択して「オフライン抽出実行」を押してください。</p>
        ) : (
          <div className="detail-stack">
            <div className="banner banner-info">
              untrustedData={String(result.untrustedData)} · provenance={result.provenanceKind ?? "USER_PROVIDED"} ·
              status={result.status} · digest=<code>{result.sourceDigest.slice(0, 16)}</code> · encoding=
              {result.encodingUsed}
            </div>
            <p className="muted">
              出典URL: <code>{result.baseUrl}</code> · 収集時刻 (fetchedAt): <code>{result.fetchedAt}</code> · 抽出時刻
              (extractedAt): <code>{result.extractedAt}</code>
            </p>
            {(result.provenanceKind ?? "USER_PROVIDED") === "USER_PROVIDED" && (
              <div className="banner banner-error">
                未検証ソース (USER_PROVIDED): サーバー取得証明がないため、一次証拠・確定利益には昇格されません。
              </div>
            )}
            {result.promptInjectionSignals.length > 0 && (
              <div className="banner banner-error">
                Prompt Injection 兆候をデータとして隔離検知: {result.promptInjectionSignals.join(", ")}
              </div>
            )}
            {result.contradictions.length > 0 && (
              <div className="banner banner-error">
                矛盾・レイヤー差分検知 ({result.contradictions.length}件):{" "}
                {result.contradictions
                  .map(
                    (c) =>
                      `${c.role} (${c.reason}: ${c.entries
                        .map((e) => `${e.sourceLayer}=${e.normalizedValue ?? "UNKNOWN"}`)
                        .join(" vs ")})`,
                  )
                  .join(" | ")}
              </div>
            )}
            {diffs.length > 0 && (
              <div>
                <h3>前回抽出との差分 (Diff: {diffs.length}件)</h3>
                <ul className="compact-list">
                  {diffs.map((d) => (
                    <li key={d.key}>
                      <code>{d.key}</code>: {d.prevValue} ({d.prevState}) → <strong>{d.currValue}</strong> (
                      {d.currState})
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {result.warnings.length > 0 && <p className="muted">Warnings: {result.warnings.join(", ")}</p>}
            <h3>抽出フィールド ({result.fields.length})</h3>
            <ul className="compact-list">
              {result.fields.map((f, idx) => (
                <li key={`${f.fieldKey}-${f.sourceLayer}-${idx}`}>
                  <strong>{f.fieldKey}</strong> [{f.role}] · state=<code>{f.valueState}</code> · val=
                  <code>{f.normalizedValue === null ? "UNKNOWN" : String(f.normalizedValue)}</code>
                  {f.currency ? ` ${f.currency}` : ""} · layer={f.sourceLayer} · verified=
                  <strong>{String(f.verified)}</strong>
                  {f.unknownReason ? ` · unknownReason=${f.unknownReason}` : ""}
                  {f.locator
                    ? ` · locator=${f.locator.kind}:${f.locator.selector} byteSpan=${
                        f.locator.byteSpan ? f.locator.byteSpan.join("..") : "none"
                      }`
                    : " · locator=UNVERIFIED"}
                </li>
              ))}
            </ul>
            {result.evidence && result.evidence.length > 0 && (
              <div>
                <h3>Evidence 引用・ロケーション ({result.evidence.length})</h3>
                <ul className="compact-list">
                  {result.evidence.map((ev, idx) => (
                    <li key={`${ev.fieldKey}-${ev.sourceLayer}-ev-${idx}`}>
                      <code>{ev.fieldKey}</code> [{ev.verification}] · url=<code>{ev.baseUrl}</code> · fetchedAt=
                      <code>{ev.fetchedAt}</code> · acqVerified={String(ev.verifiedAcquisition)} · locVerified=
                      {String(ev.verifiedLocator)}
                      {ev.locator ? ` · selector=${ev.locator.kind}:${ev.locator.selector}` : ""}
                      {ev.rawExcerpt ? ` · excerpt="${ev.rawExcerpt.slice(0, 80)}"` : ""}
                      {ev.unknownReason ? ` · unknown=${ev.unknownReason}` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {result.tables.length > 0 && (
              <div>
                <h3>Tables ({result.tables.length})</h3>
                {result.tables.map((t) => (
                  <p key={t.tableIndex} className="muted">
                    Table #{t.tableIndex + 1}: {t.rows.length} rows · warnings={t.warnings.join(",") || "none"}
                  </p>
                ))}
              </div>
            )}
            <h3>Main Text (Budget {result.budget.charsUsed}/{result.budget.charBudget})</h3>
            <pre className="event-log">{result.mainText || "(テキストなし)"}</pre>
          </div>
        )}
      </div>
    </div>
  );
}
