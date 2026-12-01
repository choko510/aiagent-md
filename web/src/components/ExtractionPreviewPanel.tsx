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
      setResult(res);
    } catch (err) {
      setErrMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="console-grid" data-testid="extraction-preview-panel">
      <div className="panel">
        <h2>Web Extraction Engine (Offline Worker)</h2>
        {caps && (
          <p className="muted">
            状態: <strong>{caps.enabled ? "有効" : `無効 (${caps.reason})`}</strong> · 隔離:{" "}
            <code>{caps.isolation}</code> · {caps.parserName}@{caps.parserVersion}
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
                {a.artifactId.slice(0, 8)} · HTTP {a.statusCode} · {a.sourceDigest.slice(0, 12)} · {a.baseUrl}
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
              untrustedData={String(result.untrustedData)} · status={result.status} · digest=
              <code>{result.sourceDigest.slice(0, 16)}</code> · encoding={result.encodingUsed}
            </div>
            {result.promptInjectionSignals.length > 0 && (
              <div className="banner banner-error">
                Prompt Injection 兆候をデータとして隔離検知: {result.promptInjectionSignals.join(", ")}
              </div>
            )}
            {result.contradictions.length > 0 && (
              <div className="banner banner-error">
                矛盾検知 ({result.contradictions.length}件):{" "}
                {result.contradictions.map((c) => `${c.role} (${c.reason})`).join(", ")}
              </div>
            )}
            {result.warnings.length > 0 && (
              <p className="muted">Warnings: {result.warnings.join(", ")}</p>
            )}
            <h3>抽出フィールド ({result.fields.length})</h3>
            <ul className="compact-list">
              {result.fields.map((f, idx) => (
                <li key={`${f.fieldKey}-${f.sourceLayer}-${idx}`}>
                  <strong>{f.fieldKey}</strong> [{f.role}] · state=<code>{f.valueState}</code> · val=
                  <code>{f.normalizedValue === null ? "unknown" : String(f.normalizedValue)}</code>
                  {f.currency ? ` ${f.currency}` : ""} · layer={f.sourceLayer} · verified=
                  <strong>{String(f.verified)}</strong>
                  {f.locator ? ` · locator=${f.locator.kind}:${f.locator.selector}` : ""}
                </li>
              ))}
            </ul>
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
