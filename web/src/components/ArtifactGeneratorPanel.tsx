import { useCallback, useEffect, useState } from "react";
import ConfirmDialog, { type ConfirmRequest } from "./ConfirmDialog";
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
  seedImageArtifactId?: string;
  seedGoalSummary?: string;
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

export default function ArtifactGeneratorPanel({
  authenticated,
  apiFetch,
  seedImageArtifactId,
  seedGoalSummary,
}: Props) {
  const [caps, setCaps] = useState<GeneratedArtifactCapabilities | null>(null);
  const [format, setFormat] = useState<GeneratedArtifactFormat>("pptx");
  const [fileName, setFileName] = useState<string>(PRESETS.pptx.fileName);
  const [planText, setPlanText] = useState<string>(() => JSON.stringify(PRESETS.pptx.plan, null, 2));
  const [embedImageId, setEmbedImageId] = useState<string>(seedImageArtifactId ?? "");
  const [artifacts, setArtifacts] = useState<GeneratedArtifactRef[]>([]);
  const [selected, setSelected] = useState<GeneratedArtifactPreviewResponse | null>(null);
  const [versions, setVersions] = useState<GeneratedArtifactRef[]>([]);
  const [slideNum, setSlideNum] = useState<number>(3);
  const [slideTitle, setSlideTitle] = useState<string>("改訂版スライド3");
  const [slideBullet, setSlideBullet] = useState<string>("最新データを反映");
  const [revisePlanText, setRevisePlanText] = useState<string>("");
  const [reviseFileName, setReviseFileName] = useState<string>("");
  const [reviseNote, setReviseNote] = useState<string>("");
  const [progressStage, setProgressStage] = useState<string>("待機中");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmReq, setConfirmReq] = useState<ConfirmRequest | null>(null);

  useEffect(() => {
    if (seedImageArtifactId) {
      setEmbedImageId(seedImageArtifactId);
    }
  }, [seedImageArtifactId]);

  useEffect(() => {
    if (seedGoalSummary) {
      setReviseNote(seedGoalSummary);
    }
  }, [seedGoalSummary]);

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
    setProgressStage("構造検査・プレビュー取得中...");
    try {
      const [detailRes, previewRes] = await Promise.all([
        apiFetch<{ artifact: GeneratedArtifactRef; versions: GeneratedArtifactRef[]; manifest?: Record<string, unknown> }>(
          `/v1/artifacts/generated/${encodeURIComponent(artifactId)}`,
        ),
        apiFetch<GeneratedArtifactPreviewResponse>(
          `/v1/artifacts/generated/${encodeURIComponent(artifactId)}/preview`,
        ),
      ]);
      setSelected(previewRes);
      setVersions(detailRes.versions);
      setReviseFileName(previewRes.artifact.fileName);
      setRevisePlanText(JSON.stringify(PRESETS[previewRes.artifact.format].plan, null, 2));
      setProgressStage("検査完了");
    } catch (err) {
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
      setProgressStage("エラー");
    } finally {
      setBusy(false);
    }
  };

  const injectImageIntoPlan = () => {
    const trimmed = embedImageId.trim();
    if (!trimmed) return;
    try {
      const parsed = JSON.parse(planText) as Record<string, unknown>;
      if (format === "docx") {
        const blocks = Array.isArray(parsed.blocks) ? [...parsed.blocks] : [];
        blocks.push({ kind: "image", artifactId: trimmed, caption: "添付画像", widthInches: 4.5 });
        parsed.blocks = blocks;
      } else if (format === "pptx") {
        const slides = Array.isArray(parsed.slides) ? [...parsed.slides] : [];
        slides.push({
          layout: "image",
          title: "添付画像スライド",
          bullets: ["オーナー権限検証済み画像を参照"],
          image: { artifactId: trimmed, caption: "添付画像" },
        });
        parsed.slides = slides;
      } else {
        setError("画像Artifact埋め込みは DOCX / PPTX プランのみ対応しています。");
        return;
      }
      setPlanText(JSON.stringify(parsed, null, 2));
      setStatus(`画像Artifact (${trimmed.slice(0, 8)}...) をプランに組み込みました。`);
    } catch (err) {
      setError(String(err));
    }
  };

  const handleGenerate = async () => {
    setBusy(true);
    setError(null);
    setStatus(null);
    setProgressStage("隔離ワーカーで生成・再オープン検査中...");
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
      setProgressStage("完了 (検査合格)");
      setStatus(`生成完了: ${res.artifact.fileName} (v${res.artifact.version}, ${res.artifact.byteSize} bytes)`);
      await loadCapabilitiesAndList();
      await inspectArtifact(res.artifact.artifactId);
    } catch (err) {
      setProgressStage("失敗");
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleAgentGenerateTask = async () => {
    setBusy(true);
    setError(null);
    setStatus(null);
    setProgressStage("Agent Task 経由で generate_artifact を投入中...");
    try {
      const goal = [
        `generate_artifact ツールで ${format.toUpperCase()} ファイル (${fileName}) を生成してください。`,
        seedGoalSummary ? `コンテキスト: ${seedGoalSummary}` : "",
        embedImageId.trim() ? `埋め込み画像Artifact ID: ${embedImageId.trim()}` : "",
        `Plan JSON: ${planText}`,
      ]
        .filter(Boolean)
        .join("\n");
      const created = await apiFetch<{ taskId: string }>("/v1/tasks", {
        method: "POST",
        body: JSON.stringify({ schemaVersion: "1.0", goal, profile: "research" }),
      });
      setProgressStage("Agent Task 投入完了");
      setStatus(`Agent Task を作成しました: ${created.taskId}（Tool Gateway 経由で generate_artifact を実行します）`);
    } catch (err) {
      setProgressStage("失敗");
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const executeRevisePptxSlide = async (confirmOverwrite: boolean) => {
    if (!selected) return;
    setBusy(true);
    setError(null);
    setStatus(null);
    setProgressStage("Plan再生成による改訂中...");
    try {
      const res = await apiFetch<{ artifact: GeneratedArtifactRef; reviseMode?: string }>(
        `/v1/artifacts/generated/${encodeURIComponent(selected.artifact.artifactId)}/revise`,
        {
          method: "POST",
          body: JSON.stringify({
            schemaVersion: "1.0",
            editMode: "plan_regeneration",
            expectedParentSha256: selected.artifact.sha256,
            requireOverwriteApproval: true,
            confirmOverwrite,
            instruction: reviseNote.trim() || undefined,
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
      setProgressStage("改訂版生成完了");
      setStatus(
        `新版を作成しました (${res.reviseMode ?? "plan_regeneration"}): v${res.artifact.version} (親: ${selected.artifact.artifactId.slice(0, 8)})`,
      );
      await loadCapabilitiesAndList();
      await inspectArtifact(res.artifact.artifactId);
    } catch (err) {
      setProgressStage("失敗");
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
      setConfirmReq(null);
    }
  };

  const handleRevisePptxSlide = () => {
    if (!selected) return;
    setConfirmReq({
      requestId: `revise-slide-${selected.artifact.artifactId}-${Date.now()}`,
      title: "同名ファイルでのPlan再生成を確認",
      summary: `親Artifact (${selected.artifact.fileName}, SHA-256: ${selected.artifact.sha256.slice(0, 12)}…) から新版を再生成します。`,
      details: [
        { label: "方式", value: "plan_regeneration (バイナリ直接編集ではありません)" },
        { label: "対象スライド", value: `#${slideNum}` },
      ],
      confirmLabel: "承認して再生成",
      onConfirm: () => executeRevisePptxSlide(true),
    });
  };

  const executeRevisePlan = async (confirmOverwrite: boolean) => {
    if (!selected) return;
    setBusy(true);
    setError(null);
    setStatus(null);
    setProgressStage("Plan再生成による改訂中...");
    try {
      const parsed = JSON.parse(revisePlanText) as Record<string, unknown>;
      const res = await apiFetch<{ artifact: GeneratedArtifactRef; reviseMode?: string }>(
        `/v1/artifacts/generated/${encodeURIComponent(selected.artifact.artifactId)}/revise`,
        {
          method: "POST",
          body: JSON.stringify({
            schemaVersion: "1.0",
            editMode: "plan_regeneration",
            expectedParentSha256: selected.artifact.sha256,
            requireOverwriteApproval: true,
            confirmOverwrite,
            fileName: reviseFileName.trim() || undefined,
            instruction: reviseNote.trim() || undefined,
            plan: parsed,
          }),
        },
      );
      setProgressStage("改訂版生成完了");
      setStatus(
        `Plan再生成で新版を作成しました (${res.reviseMode ?? "plan_regeneration"}): v${res.artifact.version}`,
      );
      await loadCapabilitiesAndList();
      await inspectArtifact(res.artifact.artifactId);
    } catch (err) {
      setProgressStage("失敗");
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
      setConfirmReq(null);
    }
  };

  const handleRevisePlan = () => {
    if (!selected) return;
    const nextName = reviseFileName.trim() || selected.artifact.fileName;
    if (nextName === selected.artifact.fileName) {
      setConfirmReq({
        requestId: `revise-plan-${selected.artifact.artifactId}-${Date.now()}`,
        title: "同名ファイルでのPlan再生成を確認",
        summary: `親Artifact (${selected.artifact.fileName}, SHA-256: ${selected.artifact.sha256.slice(0, 12)}…) と同じファイル名で新版をPlan再生成します。`,
        details: [
          { label: "方式", value: "plan_regeneration (round-trip直接編集未対応)" },
          { label: "出力ファイル名", value: nextName },
        ],
        confirmLabel: "承認して再生成",
        onConfirm: () => executeRevisePlan(true),
      });
      return;
    }
    void executeRevisePlan(false);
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
            {caps.deckBackends.active} (DeckCraft: {caps.deckBackends.deckcraftMcp}
            {caps.deckBackends.fallbackActive ? " · python-pptx fallback" : ""}) / 暗号化:{" "}
            {caps.encryptedAtRest ? `有効 (${caps.keyVersion ?? "active"})` : "無効"} / 視覚QA:{" "}
            {caps.visualQaPerformed ? "実施済み" : "未実施 (構造検査のみ)"}
          </span>
        )}
      </p>
      <p className="muted">処理状態: {progressStage}</p>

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
          <button
            type="button"
            disabled={busy || !authenticated}
            onClick={() => void handleAgentGenerateTask()}
          >
            Agent経由で生成タスク投入
          </button>
        </div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 8 }}>
          <label>
            埋め込み画像Artifact ID (MMI/生成済み PNG等):{" "}
            <input
              aria-label="Embed image artifactId"
              value={embedImageId}
              placeholder="UUID"
              onChange={(e) => setEmbedImageId(e.target.value)}
            />
          </label>
          <button type="button" disabled={busy || !embedImageId.trim()} onClick={injectImageIntoPlan}>
            プランに画像参照を追加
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
            {selected.inspection.visualQaPerformed === false && " / 視覚ラスタQA未実施(visualQaPerformed=false)"}
            {typeof selected.artifact.metadataEncrypted === "boolean" &&
              ` / メタデータ暗号化: ${selected.artifact.metadataEncrypted ? selected.artifact.keyVersion ?? "AES-GCM" : "OFF"}`}
          </p>
          <p style={{ marginBottom: 8 }}>
            <a href={selected.artifact.downloadUrl} target="_blank" rel="noreferrer">
              ファイルをダウンロード ({selected.artifact.fileName})
            </a>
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
              <h5>スライド部分改訂（plan_regeneration: 元版を保持して新版を再生成）</h5>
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

          <div style={{ marginTop: 12, borderTop: "1px solid #e5ebf3", paddingTop: 10 }}>
            <h5>プラン再生成による改訂（plan_regeneration — Officeバイナリ直接ラウンドトリップ編集ではありません）</h5>
            <p className="muted">
              既存ファイル内の外部手編集スタイル・マクロ等は維持されず、検証済みPlanから新しいバージョンとして再生成します。
            </p>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 6 }}>
              <label>
                新版ファイル名:{" "}
                <input value={reviseFileName} onChange={(e) => setReviseFileName(e.target.value)} />
              </label>
              <label>
                改訂メモ:{" "}
                <input
                  value={reviseNote}
                  placeholder="例: Q4数値を更新"
                  onChange={(e) => setReviseNote(e.target.value)}
                />
              </label>
              <button type="button" disabled={busy} onClick={() => void handleRevisePlan()}>
                改訂版を再生成
              </button>
            </div>
            <textarea
              aria-label="Revision plan JSON"
              rows={6}
              style={{ width: "100%", fontFamily: "monospace", fontSize: 12 }}
              value={revisePlanText}
              onChange={(e) => setRevisePlanText(e.target.value)}
            />
          </div>
        </div>
      )}
      <ConfirmDialog request={confirmReq} busy={busy} onClose={() => setConfirmReq(null)} />
    </div>
  );
}
