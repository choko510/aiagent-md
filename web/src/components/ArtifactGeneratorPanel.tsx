import { useCallback, useEffect, useState } from "react";
import {
  ApiClientError,
  type GeneratedArtifactCapabilities,
  type GeneratedArtifactFormat,
  type GeneratedArtifactPreviewResponse,
  type GeneratedArtifactRef,
} from "../api/client";

type Props = {
  authenticated: boolean;
  apiFetch: <T>(path: string, init?: RequestInit) => Promise<T>;
};

const PRESETS: Record<GeneratedArtifactFormat, { fileName: string; plan: Record<string, unknown> }> = {
  pptx: {
    fileName: "market-summary.pptx",
    plan: {
      title: "市場分析サマリー",
      aspectRatio: "16:9",
      language: "ja",
      slides: [
        { layout: "title", title: "市場分析サマリー", subtitle: "2026年Q4レポート", speakerNotes: "導入スライド" },
        {
          layout: "title_content",
          title: "主要トレンド",
          bullets: ["国内需要の回復", "自動化の導入拡大", "品質検査の自動化"],
          speakerNotes: "3つの主要ポイントを説明",
        },
        {
          layout: "table",
          title: "四半期比較",
          table: { headers: ["四半期", "売上(百万円)", "前年比"], rows: [["Q1", "120", "+5%"], ["Q2", "145", "+12%"]] },
        },
      ],
    },
  },
  docx: {
    fileName: "report.docx",
    plan: {
      title: "業務報告書",
      subtitle: "月次進捗まとめ",
      language: "ja",
      blocks: [
        { kind: "heading", text: "1. 概要", level: 1 },
        { kind: "paragraph", text: "今月の生成基盤の検証は計画通りに完了しました。" },
        { kind: "table", headers: ["項目", "状態"], rows: [["構造検証", "合格"], ["日本語設定", "適用済み"]] },
      ],
    },
  },
  xlsx: {
    fileName: "metrics.xlsx",
    plan: {
      title: "集計表",
      sheets: [
        {
          name: "Summary",
          columns: [{ index: 0, width: 22 }, { index: 1, width: 14 }],
          rows: [
            ["項目", "金額"],
            ["売上A", 1200],
            ["売上B", 1800],
            ["合計", { kind: "formula", formula: "=SUM(B2:B3)" }],
          ],
        },
      ],
    },
  },
  pdf: {
    fileName: "brief.pdf",
    plan: {
      title: "日本語概要レポート",
      language: "ja",
      blocks: [
        { kind: "heading", text: "第1章 背景", level: 1 },
        { kind: "paragraph", text: "隔離ワーカー内で生成されたPDFの構造検査済みサンプルです。" },
        { kind: "table", headers: ["区分", "件数"], rows: [["検証済み", "10"], ["保留", "0"]] },
      ],
    },
  },
  png: {
    fileName: "chart.png",
    plan: {
      title: "月別推移グラフ",
      chartType: "bar",
      xLabel: "月",
      yLabel: "件数",
      categories: ["10月", "11月", "12月"],
      series: [{ name: "完了件数", values: [18, 24, 31] }],
    },
  },
  svg: {
    fileName: "chart.svg",
    plan: {
      title: "月別推移グラフ (SVG)",
      chartType: "line",
      categories: ["10月", "11月", "12月"],
      series: [{ name: "完了件数", values: [18, 24, 31] }],
    },
  },
  html: {
    fileName: "summary.html",
    plan: {
      title: "概要レポート",
      subtitle: "CSP保護済み出力",
      language: "ja",
      sections: [{ heading: "結果", paragraphs: ["外部URLおよびスクリプトは禁止されています。"] }],
    },
  },
};

export default function ArtifactGeneratorPanel({ authenticated, apiFetch }: Props) {
  const [caps, setCaps] = useState<GeneratedArtifactCapabilities | null>(null);
  const [format, setFormat] = useState<GeneratedArtifactFormat>("pptx");
  const [fileName, setFileName] = useState<string>(PRESETS.pptx.fileName);
  const [planText, setPlanText] = useState<string>(() => JSON.stringify(PRESETS.pptx.plan, null, 2));
  const [artifacts, setArtifacts] = useState<GeneratedArtifactRef[]>([]);
  const [selected, setSelected] = useState<GeneratedArtifactPreviewResponse | null>(null);
  const [versions, setVersions] = useState<GeneratedArtifactRef[]>([]);
  const [slideNum, setSlideNum] = useState<number>(3);
  const [slideTitle, setSlideTitle] = useState<string>("改訂版スライド3");
  const [slideBullet, setSlideBullet] = useState<string>("最新データを反映");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadCapabilitiesAndList = useCallback(async () => {
    try {
      const capRes = await apiFetch<GeneratedArtifactCapabilities>("/v1/artifacts/generated/capabilities");
      setCaps(capRes);
      if (capRes.enabled && authenticated) {
        const listRes = await apiFetch<{ artifacts: GeneratedArtifactRef[] }>("/v1/artifacts/generated");
        setArtifacts(listRes.artifacts);
      }
    } catch (err) {
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    }
  }, [apiFetch, authenticated]);

  useEffect(() => {
    void loadCapabilitiesAndList();
  }, [loadCapabilitiesAndList]);

  const selectFormat = (nextFmt: GeneratedArtifactFormat) => {
    setFormat(nextFmt);
    setFileName(PRESETS[nextFmt].fileName);
    setPlanText(JSON.stringify(PRESETS[nextFmt].plan, null, 2));
  };

  const inspectArtifact = async (artifactId: string) => {
    setBusy(true);
    setError(null);
    try {
      const [detailRes, previewRes] = await Promise.all([
        apiFetch<{ artifact: GeneratedArtifactRef; versions: GeneratedArtifactRef[] }>(
          `/v1/artifacts/generated/${encodeURIComponent(artifactId)}`,
        ),
        apiFetch<GeneratedArtifactPreviewResponse>(
          `/v1/artifacts/generated/${encodeURIComponent(artifactId)}/preview`,
        ),
      ]);
      setSelected(previewRes);
      setVersions(detailRes.versions);
    } catch (err) {
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleGenerate = async () => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const parsedPlan = JSON.parse(planText) as Record<string, unknown>;
      const res = await apiFetch<{ artifact: GeneratedArtifactRef }>("/v1/artifacts/generated", {
        method: "POST",
        body: JSON.stringify({
          schemaVersion: "1.0",
          format,
          fileName,
          plan: parsedPlan,
        }),
      });
      setStatus(`生成完了: ${res.artifact.fileName} (v${res.artifact.version}, ${res.artifact.byteSize} bytes)`);
      await loadCapabilitiesAndList();
      await inspectArtifact(res.artifact.artifactId);
    } catch (err) {
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRevisePptxSlide = async () => {
    if (!selected) return;
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const res = await apiFetch<{ artifact: GeneratedArtifactRef }>(
        `/v1/artifacts/generated/${encodeURIComponent(selected.artifact.artifactId)}/revise`,
        {
          method: "POST",
          body: JSON.stringify({
            schemaVersion: "1.0",
            slideUpdates: [
              {
                slideNumber: slideNum,
                slide: {
                  layout: "title_content",
                  title: slideTitle,
                  bullets: [slideBullet],
                },
              },
            ],
          }),
        },
      );
      setStatus(`新版を作成しました: v${res.artifact.version} (親: ${selected.artifact.artifactId.slice(0, 8)})`);
      await loadCapabilitiesAndList();
      await inspectArtifact(res.artifact.artifactId);
    } catch (err) {
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRevoke = async (artifactId: string) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/v1/artifacts/generated/${encodeURIComponent(artifactId)}`, { method: "DELETE" });
      setStatus("生成Artifactを削除(Revoke)しました。");
      if (selected?.artifact.artifactId === artifactId) {
        setSelected(null);
      }
      await loadCapabilitiesAndList();
    } catch (err) {
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="panel">
      <h3>ドキュメント・資料生成 (AI-02)</h3>
      <p className="muted">
        隔離ワーカー内で構造化プランから成果物を生成し、再オープン検査を通過したもののみ保存します。
        {caps && (
          <span>
            {" "}
            状態: {caps.enabled ? `有効 (${caps.isolation})` : `無効 (${caps.reason})`} / Deck backend:{" "}
            {caps.deckBackends.active} (DeckCraft: {caps.deckBackends.deckcraftMcp})
          </span>
        )}
      </p>

      {!authenticated && <p className="warn">生成・閲覧にはログインが必要です。</p>}
      {caps && !caps.enabled && (
        <p className="warn">
          現在 Artifact Generation は既定無効または未認証です ({caps.reason})。AIAGENT_ARTIFACT_GEN_ENABLED=1 で有効化されます。
        </p>
      )}
      {status && <p className="status-ok">{status}</p>}
      {error && <p className="status-err">{error}</p>}

      <div className="card" style={{ marginTop: 12 }}>
        <h4>新規生成</h4>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 8 }}>
          <label>
            形式:{" "}
            <select
              aria-label="Artifact format"
              value={format}
              onChange={(e) => selectFormat(e.target.value as GeneratedArtifactFormat)}
            >
              {(["pptx", "docx", "xlsx", "pdf", "png", "svg", "html"] as GeneratedArtifactFormat[]).map((f) => (
                <option key={f} value={f}>
                  {f.toUpperCase()}
                </option>
              ))}
            </select>
          </label>
          <label>
            ファイル名:{" "}
            <input
              aria-label="Artifact fileName"
              value={fileName}
              onChange={(e) => setFileName(e.target.value)}
            />
          </label>
          <button
            type="button"
            disabled={busy || !authenticated || !caps?.enabled}
            onClick={() => void handleGenerate()}
          >
            生成して検査
          </button>
        </div>
        <textarea
          aria-label="Artifact generation plan JSON"
          rows={10}
          style={{ width: "100%", fontFamily: "monospace", fontSize: 12 }}
          value={planText}
          onChange={(e) => setPlanText(e.target.value)}
        />
      </div>

      <div className="card" style={{ marginTop: 12 }}>
        <h4>生成済み一覧 ({artifacts.length})</h4>
        {artifacts.length === 0 ? (
          <p className="muted">生成済みArtifactはありません。</p>
        ) : (
          <table className="mmi-table">
            <thead>
              <tr>
                <th>ファイル名</th>
                <th>形式</th>
                <th>版</th>
                <th>サイズ</th>
                <th>Renderer / Font</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {artifacts.map((a) => (
                <tr key={a.artifactId}>
                  <td>{a.fileName}</td>
                  <td>{a.format}</td>
                  <td>v{a.version}</td>
                  <td>{a.byteSize} B</td>
                  <td>
                    {a.renderer} ({a.fontStatus})
                  </td>
                  <td style={{ display: "flex", gap: 6 }}>
                    <button type="button" disabled={busy} onClick={() => void inspectArtifact(a.artifactId)}>
                      検査/プレビュー
                    </button>
                    <a href={a.downloadUrl} target="_blank" rel="noreferrer">
                      DL
                    </a>
                    <button type="button" disabled={busy} onClick={() => void handleRevoke(a.artifactId)}>
                      削除
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {selected && (
        <div className="card" style={{ marginTop: 12 }}>
          <h4>
            検査・プレビュー: {selected.artifact.fileName} (v{selected.artifact.version})
          </h4>
          <p className="muted">
            SHA-256: <code>{selected.artifact.sha256}</code> / Verifier: {selected.inspection.verifier} / 検査:{" "}
            {selected.inspection.passed ? "PASS" : "FAIL"}
            {selected.artifact.format === "xlsx" && " / 数式は未評価(formulasEvaluated=false)"}
          </p>
          {selected.artifact.warnings.length > 0 && (
            <p className="warn">警告: {selected.artifact.warnings.join(", ")}</p>
          )}
          {versions.length > 1 && (
            <div style={{ marginBottom: 8 }}>
              版履歴:{" "}
              {versions.map((v) => (
                <button
                  key={v.artifactId}
                  type="button"
                  disabled={busy}
                  style={{ marginRight: 6 }}
                  onClick={() => void inspectArtifact(v.artifactId)}
                >
                  v{v.version} {v.artifactId === selected.artifact.artifactId ? "(表示中)" : ""}
                </button>
              ))}
            </div>
          )}

          {selected.preview.kind === "image" && selected.preview.downloadUrl && (
            <img
              src={selected.preview.downloadUrl}
              alt={selected.artifact.fileName}
              style={{ maxWidth: "100%", border: "1px solid #d5dfec" }}
            />
          )}
          {selected.preview.kind === "html_sandbox" && selected.preview.html && (
            <iframe
              title="HTML Preview"
              sandbox=""
              srcDoc={selected.preview.html}
              style={{ width: "100%", height: 320, border: "1px solid #d5dfec" }}
            />
          )}
          {selected.preview.kind === "structured_summary" && selected.preview.structured && (
            <pre style={{ maxHeight: 240, overflow: "auto", fontSize: 12 }}>
              {JSON.stringify(selected.preview.structured, null, 2)}
            </pre>
          )}
          {!selected.preview.available && (
            <p className="warn">プレビュー利用不可: {selected.preview.reason ?? "PREVIEW_UNAVAILABLE"}</p>
          )}

          {selected.artifact.format === "pptx" && (
            <div style={{ marginTop: 12, borderTop: "1px solid #e5ebf3", paddingTop: 10 }}>
              <h5>スライド部分改訂（元版を保持して新版を作成）</h5>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                <label>
                  スライド番号:
                  <input
                    type="number"
                    min={1}
                    max={selected.inspection.slideCount ?? 100}
                    value={slideNum}
                    onChange={(e) => setSlideNum(Number(e.target.value))}
                    style={{ width: 64 }}
                  />
                </label>
                <label>
                  新タイトル:
                  <input value={slideTitle} onChange={(e) => setSlideTitle(e.target.value)} />
                </label>
                <label>
                  新箇条書き:
                  <input value={slideBullet} onChange={(e) => setSlideBullet(e.target.value)} />
                </label>
                <button type="button" disabled={busy} onClick={() => void handleRevisePptxSlide()}>
                  このスライドだけ改訂版を作成
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
