import { FormEvent, useEffect, useRef, useState } from "react";
import type {
  DevCycleItem,
  DevDebugFindingItem,
  DevDesignDecisionItem,
  DevPrRecordItem,
  DevProjectItem,
  NtlintDryRunFile,
  NtlintDryRunHistoryItem,
  NtlintDryRunResult,
} from "../api/client";

type Props = {
  apiFetch: <T>(path: string, init?: RequestInit) => Promise<T>;
  projects: DevProjectItem[];
  selectedProjectId: string | null;
  cycles: DevCycleItem[];
  selectedCycleId: string | null;
  designs: DevDesignDecisionItem[];
  debugFindings: DevDebugFindingItem[];
  prRecords: DevPrRecordItem[];
  busy: boolean;
  onSelectProject: (projectId: string) => void;
  onSelectCycle: (cycleId: string) => void;
  onCreateProject: (payload: {
    name: string;
    repository: string;
    defaultBranch: string;
    framework: string;
    preferences: {
      designPolicy: string;
      demoAcceptancePolicy: string;
      releasePolicy: string;
    };
  }) => Promise<boolean>;
  onSelectDesignCandidate: (cycleId: string, designRevision: number, candidateId: string) => Promise<boolean>;
  onDecideDemo: (
    cycleId: string,
    designRevision: number,
    decision: "APPROVED" | "REVISION_REQUESTED" | "REJECTED",
    demoSnapshotDigest: string,
    feedback?: string,
  ) => Promise<boolean>;
  onReconcilePr: (prRecordId: string) => Promise<boolean>;
  onGuardianCheckPr: (prRecordId: string) => Promise<boolean>;
  onStopCycle?: (cycleId: string) => Promise<boolean>;
  onStartCycle?: (payload: { projectId: string; goal: string; branch?: string; baseSha?: string }) => Promise<boolean>;
};

export default function DevelopmentPanel({
  apiFetch,
  projects,
  selectedProjectId,
  cycles,
  selectedCycleId,
  designs,
  debugFindings,
  prRecords,
  busy,
  onSelectProject,
  onSelectCycle,
  onCreateProject,
  onSelectDesignCandidate,
  onDecideDemo,
  onReconcilePr,
  onGuardianCheckPr,
  onStopCycle,
  onStartCycle,
}: Props) {
  const [name, setName] = useState("");
  const [repository, setRepository] = useState("");
  const [defaultBranch, setDefaultBranch] = useState("main");
  const [framework, setFramework] = useState("web");
  const [designPolicy, setDesignPolicy] = useState("REQUIRE_USER_SELECTION");
  const [demoAcceptancePolicy, setDemoAcceptancePolicy] = useState("REQUIRE_USER_APPROVAL");
  const [releasePolicy, setReleasePolicy] = useState("PR_AFTER_APPROVED_SCOPE");
  const [viewportMode, setViewportMode] = useState<"desktop" | "mobile">("desktop");
  const [themeMode, setThemeMode] = useState<"light" | "dark">("light");
  const [feedback, setFeedback] = useState("");
  const [semanticFiles, setSemanticFiles] = useState<NtlintDryRunFile[]>([]);
  const [semanticSelected, setSemanticSelected] = useState<string[]>([]);
  const [semanticArm, setSemanticArm] = useState<"bare" | "file">("bare");
  const [semanticApprovedArm, setSemanticApprovedArm] = useState<"bare" | "file" | null>(null);
  const [semanticHistory, setSemanticHistory] = useState<NtlintDryRunHistoryItem[]>([]);
  const [semanticHistoryUnavailable, setSemanticHistoryUnavailable] = useState(false);
  const [semanticResult, setSemanticResult] = useState<NtlintDryRunResult | null>(null);
  const [semanticResultScope, setSemanticResultScope] = useState("");
  const [semanticLoadedScope, setSemanticLoadedScope] = useState("");
  const [semanticState, setSemanticState] = useState<"idle" | "loading" | "ready" | "running" | "unavailable" | "error">("idle");
  const [semanticMessage, setSemanticMessage] = useState("");
  const [semanticRefresh, setSemanticRefresh] = useState(0);
  const [semanticRequestId, setSemanticRequestId] = useState("");
  const semanticGeneration = useRef(0);
  const semanticRequestScope = useRef("");
  const [cycleGoal, setCycleGoal] = useState("");
  const [cycleBranch, setCycleBranch] = useState("");
  const [cycleBaseSha, setCycleBaseSha] = useState("");

  const activeCycle = cycles.find((c) => c.id === selectedCycleId) ?? null;
  const latestDesign = designs[0] ?? null;

  useEffect(() => {
    const generation = ++semanticGeneration.current;
    const scopeKey = `${selectedProjectId ?? ""}:${selectedCycleId ?? ""}`;
    if (semanticRequestScope.current !== scopeKey) {
      semanticRequestScope.current = scopeKey;
      setSemanticRequestId("");
    }
    if (!selectedProjectId || !selectedCycleId) {
      setSemanticFiles([]);
      setSemanticSelected([]);
      setSemanticApprovedArm(null);
      setSemanticHistory([]);
      setSemanticHistoryUnavailable(false);
      setSemanticResult(null);
      setSemanticResultScope("");
      setSemanticRequestId("");
      setSemanticLoadedScope("");
      setSemanticState("idle");
      setSemanticMessage("");
      return;
    }
    let current = true;
    const base = `/v1/development/projects/${encodeURIComponent(selectedProjectId)}/cycles/${encodeURIComponent(selectedCycleId)}/ntlint`;
    setSemanticState("loading");
    setSemanticMessage("");
    setSemanticHistory([]);
    setSemanticHistoryUnavailable(false);
    Promise.allSettled([
      apiFetch<{ status: string; commitSha: string; files: NtlintDryRunFile[]; approvedArm?: "bare" | "file" }>(`${base}/candidates`),
      apiFetch<{ status: string; items: NtlintDryRunHistoryItem[] }>(`${base}/history`),
    ])
      .then(([candidateResult, historyResult]) => {
        if (!current || semanticGeneration.current !== generation) return;
        const historyResponse = historyResult.status === "fulfilled" ? historyResult.value : null;
        setSemanticHistory(historyResponse?.items ?? []);
        setSemanticHistoryUnavailable(historyResponse === null);
        setSemanticLoadedScope(scopeKey);
        if (candidateResult.status === "rejected") throw candidateResult.reason;
        const candidateResponse = candidateResult.value;
        if (candidateResponse.status !== "AVAILABLE" || !Array.isArray(candidateResponse.files)) {
          throw new Error("RunnerUnavailable");
        }
        setSemanticFiles(candidateResponse.files);
        setSemanticSelected(candidateResponse.files.map((file) => file.path).slice(0, 55));
        setSemanticApprovedArm(candidateResponse.approvedArm ?? null);
        if (candidateResponse.approvedArm) setSemanticArm(candidateResponse.approvedArm);
        if (!historyResponse) setSemanticMessage("実行履歴を読み込めませんでした。dry-run は実行できます。");
        setSemanticState("ready");
      })
      .catch((error: unknown) => {
        if (!current || semanticGeneration.current !== generation) return;
        const status = typeof error === "object" && error !== null && "status" in error ? Number(error.status) : 0;
        const code = typeof error === "object" && error !== null && "code" in error ? String(error.code) : "";
        setSemanticState(status === 503 || code.includes("UNAVAILABLE") ? "unavailable" : "error");
        setSemanticMessage(
          status === 503 || code.includes("UNAVAILABLE")
            ? "dry-run は利用できません。開発用実行器、分離された source worker、有効な Run と snapshot、事前承認済みの対象一式を確認してください。"
            : "対象ファイルまたは実行履歴を読み込めませんでした。",
        );
        setSemanticLoadedScope(scopeKey);
      });
    return () => { current = false; };
  }, [apiFetch, selectedProjectId, selectedCycleId, semanticRefresh]);

  async function handleNtlintDryRun() {
    if (!selectedProjectId || !selectedCycleId || !semanticSelected.length || semanticState !== "ready") return;
    const projectId = selectedProjectId;
    const cycleId = selectedCycleId;
    const generation = semanticGeneration.current;
    const scopeKey = `${projectId}:${cycleId}`;
    const requestId = semanticRequestId || crypto.randomUUID();
    if (!semanticRequestId) setSemanticRequestId(requestId);
    setSemanticState("running");
    setSemanticMessage("");
    setSemanticResult(null);
    const base = `/v1/development/projects/${encodeURIComponent(projectId)}/cycles/${encodeURIComponent(cycleId)}/ntlint`;
    try {
      const result = await apiFetch<NtlintDryRunResult>(`${base}/dry-run/user-request`, {
        method: "POST",
        body: JSON.stringify({ paths: semanticSelected, arm: semanticArm, requestId }),
      });
      if (generation !== semanticGeneration.current) return;
      setSemanticResult(result);
      setSemanticResultScope(scopeKey);
      setSemanticRequestId("");
      setSemanticState("ready");
      try {
        const history = await apiFetch<{ status: string; items: NtlintDryRunHistoryItem[] }>(`${base}/history`);
        if (generation === semanticGeneration.current) {
          setSemanticHistory(history.items ?? []);
          setSemanticHistoryUnavailable(false);
        }
      } catch {
        if (generation === semanticGeneration.current) {
          setSemanticHistoryUnavailable(true);
          setSemanticMessage("dry-run は完了しましたが、履歴の再取得に失敗しました。");
        }
      }
    } catch (error) {
      if (generation !== semanticGeneration.current) return;
      const status = typeof error === "object" && error !== null && "status" in error ? Number(error.status) : 0;
      const code = typeof error === "object" && error !== null && "code" in error ? String(error.code) : "";
      setSemanticState(status === 503 || code.includes("UNAVAILABLE") ? "unavailable" : "error");
      setSemanticMessage(status === 503 || code.includes("UNAVAILABLE")
        ? "dry-run は利用できません。開発用実行器、source worker、Run と snapshot、事前承認済みの対象一式が現在も有効か確認してください。"
        : `dry-run に失敗しました (${code || "request failed"})`);
    }
  }

  async function handleCreateProject(e: FormEvent) {
    e.preventDefault();
    if (!name.trim() || !repository.trim()) return;
    const ok = await onCreateProject({
      name: name.trim(),
      repository: repository.trim(),
      defaultBranch: defaultBranch.trim() || "main",
      framework,
      preferences: { designPolicy, demoAcceptancePolicy, releasePolicy },
    });
    if (ok) {
      setName("");
      setRepository("");
    }
  }

  return (
    <div className="console-split" data-testid="development-panel">
      <section className="card" aria-label="Semantic Test Quality">
        <h3>Semantic Test Quality</h3>
        <p>固定 ntlint CLI の dry-run で、選択したテストの検出数と Provider 使用量の概算を表示します。外部 Provider への送信は行いません。</p>
        {activeCycle?.commitSha && <p>Commit: <code>{activeCycle.commitSha}</code></p>}
        {!selectedProjectId || !selectedCycleId ? (
          <p>プロジェクトとコミット済みサイクルを選択してください。</p>
        ) : semanticLoadedScope !== `${selectedProjectId}:${selectedCycleId}` || semanticState === "loading" ? (
          <p role="status">対象ファイルと実行履歴を確認しています…</p>
        ) : semanticState === "unavailable" || semanticState === "error" ? (
          <div>
            <p role="status">{semanticMessage || "dry-run は利用できません。"}</p>
            <button type="button" onClick={() => setSemanticRefresh((current) => current + 1)}>再読み込み</button>
          </div>
        ) : (
          <>
            <fieldset disabled={semanticState === "running" || semanticState !== "ready"} className="stack-form">
              <legend>対象テストファイル (最大55)</legend>
              {semanticApprovedArm && <p>実行には事前承認されたファイル全件と arm の一致が必要です。</p>}
              {semanticFiles.length === 0 ? <p>対象ファイルがありません。</p> : semanticFiles.map((file) => (
                <label className="field-label" key={file.path}>
                  <input
                    type="checkbox"
                    checked={semanticSelected.includes(file.path)}
                    onChange={(event) => {
                      setSemanticRequestId("");
                      setSemanticSelected((current) => event.target.checked
                        ? semanticFiles.filter((candidate) => candidate.path === file.path || current.includes(candidate.path)).map((candidate) => candidate.path).slice(0, 55)
                        : current.filter((path) => path !== file.path));
                    }}
                  />
                  {file.path} <small>{file.language}</small>
                </label>
              ))}
              <label className="field-label">
                将来の送信 arm
              <select value={semanticArm} onChange={(event) => {
                setSemanticRequestId("");
                setSemanticArm(event.target.value as "bare" | "file");
              }}>
                  <option value="bare" disabled={semanticApprovedArm === "file"}>bare: テスト本文を送信</option>
                  <option value="file" disabled={semanticApprovedArm === "bare"}>file: テスト本文を送信 (実装文脈も開示対象となる場合があります)</option>
                </select>
              </label>
              <p>この dry-run は上記 arm の検出数を測るだけで、Provider へは接続しません。実スキャンは別の認可・開示手順が必要です。</p>
              <button type="button" disabled={!semanticSelected.length || busy || semanticState === "running" || (semanticApprovedArm !== null && semanticSelected.length !== semanticFiles.length)} onClick={() => void handleNtlintDryRun()}>
                {semanticState === "running" ? "実行中…" : "dry-run を実行"}
              </button>
            </fieldset>
            {semanticMessage && <p role="status">{semanticMessage}</p>}
          </>
        )}
        {semanticResult && semanticResultScope === `${selectedProjectId}:${selectedCycleId}` && (
          <div role="status" aria-label="最新のSemantic Test Quality dry-run結果">
            <h4>{semanticResult.estimate.status === "NO_TESTS" ? "テスト未検出" : "概算結果"}</h4>
            <p>{semanticResult.estimate.tests} tests / {semanticResult.estimate.files} files / {semanticResult.estimate.questions} questions</p>
            <p>推定入力: {semanticResult.estimate.estimatedInputTokens.toLocaleString()} tokens</p>
            <p>推定費用: 約 ${semanticResult.estimate.displayedUsd} (料金 ${semanticResult.estimate.displayedUsdPerMillion}/Mtok)</p>
            <p>実費ではなく、Provider が請求した使用量でもありません。</p>
            <p>対象: {semanticResult.paths.join(", ")}</p>
          </div>
        )}
        <details>
          <summary>dry-run 履歴 ({semanticLoadedScope === `${selectedProjectId}:${selectedCycleId}` ? semanticHistory.length : 0})</summary>
          {semanticLoadedScope === `${selectedProjectId}:${selectedCycleId}` && semanticHistoryUnavailable ? <p>履歴を取得できません。</p> : semanticLoadedScope !== `${selectedProjectId}:${selectedCycleId}` || semanticHistory.length === 0 ? <p>履歴はありません。</p> : (
            <ul>
              {semanticHistory.map((item) => (
                <li key={item.executionId}>
                  {item.createdAt ?? item.executionId}: {item.estimate.tests} tests, 約 ${item.estimate.displayedUsd} — {item.paths.join(", ")}
                </li>
              ))}
            </ul>
          )}
        </details>
      </section>
      <div className="card">
        <h3>開発プロジェクト (DEV-01 / DEV-09)</h3>
        <form onSubmit={handleCreateProject} className="stack-form">
          <label className="field-label">
            プロジェクト名
            <input
              aria-label="プロジェクト名"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="例: Web Console App"
              disabled={busy}
            />
          </label>
          <label className="field-label">
            リポジトリ (owner/repo)
            <input
              aria-label="リポジトリ"
              value={repository}
              onChange={(e) => setRepository(e.target.value)}
              placeholder="例: org/demo-app"
              disabled={busy}
            />
          </label>
          <div className="action-row">
            <label className="field-label">
              既定ブランチ
              <input
                aria-label="既定ブランチ"
                value={defaultBranch}
                onChange={(e) => setDefaultBranch(e.target.value)}
                disabled={busy}
              />
            </label>
            <label className="field-label">
              フレームワーク
              <select aria-label="フレームワーク" value={framework} onChange={(e) => setFramework(e.target.value)}>
                <option value="web">web</option>
                <option value="python">python</option>
                <option value="node">node</option>
                <option value="android">android</option>
                <option value="desktop">desktop</option>
                <option value="generic">generic</option>
              </select>
            </label>
          </div>
          <div className="action-row">
            <label className="field-label">
              Design 方針
              <select
                aria-label="Design方針"
                value={designPolicy}
                onChange={(e) => setDesignPolicy(e.target.value)}
              >
                <option value="REQUIRE_USER_SELECTION">ユーザー選択必須</option>
                <option value="AUTO_RECOMMEND">推奨のみ自動提案</option>
              </select>
            </label>
            <label className="field-label">
              Demo 承認方針
              <select
                aria-label="Demo承認方針"
                value={demoAcceptancePolicy}
                onChange={(e) => setDemoAcceptancePolicy(e.target.value)}
              >
                <option value="REQUIRE_USER_APPROVAL">都度ユーザー承認</option>
                <option value="PREAUTHORIZED_BOUNDED_AUTO">有界事前承認</option>
              </select>
            </label>
          </div>
          <label className="field-label">
            公開ポリシー
            <select aria-label="公開ポリシー" value={releasePolicy} onChange={(e) => setReleasePolicy(e.target.value)}>
              <option value="LOCAL_ONLY">LOCAL_ONLY</option>
              <option value="PR_AFTER_APPROVED_SCOPE">PR_AFTER_APPROVED_SCOPE</option>
              <option value="REQUIRE_PER_ACTION_APPROVAL">REQUIRE_PER_ACTION_APPROVAL</option>
            </select>
          </label>
          <button type="submit" disabled={busy || !name.trim() || !repository.trim()}>
            プロジェクト登録
          </button>
        </form>

        <h4>登録済みプロジェクト ({projects.length})</h4>
        <ul className="item-list">
          {projects.map((p) => (
            <li key={p.id}>
              <button
                type="button"
                className={p.id === selectedProjectId ? "selected" : ""}
                data-testid={`dev-project-${p.id}`}
                onClick={() => onSelectProject(p.id)}
              >
                <strong>{p.name}</strong> ({p.repository}@{p.defaultBranch}) [{p.framework}]
              </button>
            </li>
          ))}
        </ul>

        {selectedProjectId && onStartCycle && (
          <form
            className="stack-form"
            data-testid="start-dev-cycle-form"
            onSubmit={async (e) => {
              e.preventDefault();
              if (!cycleGoal.trim()) return;
              const ok = await onStartCycle({
                projectId: selectedProjectId,
                goal: cycleGoal.trim(),
                branch: cycleBranch.trim() || undefined,
                baseSha: cycleBaseSha.trim() || undefined,
              });
              if (ok) {
                setCycleGoal("");
              }
            }}
          >
            <h4>自律開発サイクルを開始 (DEV-01 / DEV-08)</h4>
            <label className="field-label">
              自然言語ゴール
              <input
                aria-label="自律開発ゴール"
                value={cycleGoal}
                onChange={(e) => setCycleGoal(e.target.value)}
                placeholder="例: Add safe_divide with unit tests"
                disabled={busy}
              />
            </label>
            <div className="action-row">
              <label className="field-label">
                ブランチ (任意)
                <input
                  aria-label="開発ブランチ"
                  value={cycleBranch}
                  onChange={(e) => setCycleBranch(e.target.value)}
                  placeholder="feat/autonomous"
                  disabled={busy}
                />
              </label>
              <label className="field-label">
                Base SHA (任意)
                <input
                  aria-label="Base SHA"
                  value={cycleBaseSha}
                  onChange={(e) => setCycleBaseSha(e.target.value)}
                  placeholder="40桁SHA"
                  disabled={busy}
                />
              </label>
            </div>
            <button type="submit" disabled={busy || !cycleGoal.trim()}>
              自律開発を実行
            </button>
          </form>
        )}
        <h4>開発サイクル ({cycles.length})</h4>
        <ul className="item-list">
          {cycles.map((c) => (
            <li key={c.id}>
              <button
                type="button"
                className={c.id === selectedCycleId ? "selected" : ""}
                data-testid={`dev-cycle-${c.id}`}
                onClick={() => onSelectCycle(c.id)}
              >
                <span>{c.id}</span> — <code>{c.phase}</code> (Round {c.roundNumber})
              </button>
            </li>
          ))}
        </ul>
      </div>

      <div className="card">
        <h3>サイクル詳細・Design Picker・Browser Debug・PR 統合</h3>
        {!activeCycle ? (
          <p className="muted">左の一覧から開発サイクルを選択してください。</p>
        ) : (
          <div data-testid="dev-cycle-detail">
            <p>
              <strong>Cycle:</strong> <code>{activeCycle.id}</code> | <strong>Phase:</strong>{" "}
              <code>{activeCycle.phase}</code> | <strong>Commit:</strong>{" "}
              <code>{activeCycle.commitSha ? activeCycle.commitSha.slice(0, 12) : "未コミット"}</code>
            </p>
            <p className="muted">
              Repo: {activeCycle.repository} / Branch: {activeCycle.branch} / Base:{" "}
              <code>{activeCycle.baseSha.slice(0, 12)}</code> / Tests: {activeCycle.tests.length} / Reviews:{" "}
              {activeCycle.reviews.length}
            </p>
            {onStopCycle &&
              activeCycle.phase !== "BLOCKED" &&
              activeCycle.phase !== "UNKNOWN_EXTERNAL_EFFECT" && (
                <div className="action-row" style={{ marginBottom: "8px" }}>
                  <button
                    type="button"
                    disabled={busy}
                    data-testid="dev-stop-cycle-btn"
                    onClick={() => void onStopCycle(activeCycle.id)}
                  >
                    サイクルを安全停止 (BLOCKED)
                  </button>
                </div>
              )}

            <section className="sub-section" data-testid="dev-tests-reviews">
              <h4>実装差分・テスト・3-Role 独立レビュー (DEV-03 / DEV-05 / DEV-08)</h4>
              <p className="muted">
                Push Receipt: <code>{activeCycle.pushReceipt ?? "未承認/未実行"}</code> | PR Receipt:{" "}
                <code>{activeCycle.prReceipt ?? "未作成"}</code>
              </p>
              {activeCycle.tests.length === 0 ? (
                <p className="muted">署名付きテスト証跡はまだありません。</p>
              ) : (
                <ul className="item-list">
                  {activeCycle.tests.map((t, idx) => (
                    <li key={`test-${idx}`}>
                      <strong>{String(t.test_id ?? t.testId ?? `test-${idx + 1}`)}</strong> — exit:{" "}
                      <code>{String(t.exit_code ?? t.exitCode ?? "?")}</code> | SHA:{" "}
                      <code>{String(t.source_commit_sha ?? t.sourceCommitSha ?? "").slice(0, 12) || "-"}</code> |
                      Receipt: <code>{String(t.receipt_ref ?? t.receiptRef ?? "-")}</code>
                    </li>
                  ))}
                </ul>
              )}
              {activeCycle.reviews.length === 0 ? (
                <p className="muted">独立レビュー結果 (functional / security / ui-e2e) はまだありません。</p>
              ) : (
                <ul className="item-list">
                  {activeCycle.reviews.map((r, idx) => {
                    const findings = Array.isArray(r.findings) ? r.findings : [];
                    return (
                      <li key={`rev-${idx}`}>
                        <strong>{String(r.reviewer_role ?? r.reviewerRole ?? "reviewer")}</strong> —{" "}
                        <code>{r.passed ? "PASS" : "FAIL"}</code> | Target SHA:{" "}
                        <code>{String(r.target_sha ?? r.targetSha ?? "").slice(0, 12) || "-"}</code> | Findings:{" "}
                        {findings.length}
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>

            <section className="sub-section" data-testid="dev-design-picker">
              <h4>Design Picker &amp; Demo 承認 (DEV-03)</h4>
              <p className="muted">
                Design / Demo 承認は UI 仕様合意のみであり、外部 Git Push・PR 作成・デプロイの Tool 承認とは分離されています。
              </p>
              {!latestDesign ? (
                <p className="muted">このサイクルの Design 候補はまだありません。</p>
              ) : (
                <div>
                  <div className="action-row">
                    <span>
                      Rev: <strong>{latestDesign.designRevision}</strong> / Demo 状態:{" "}
                      <strong data-testid="dev-demo-status">{latestDesign.demoDecision}</strong>
                    </span>
                    <button
                      type="button"
                      onClick={() => setViewportMode(viewportMode === "desktop" ? "mobile" : "desktop")}
                    >
                      表示: {viewportMode}
                    </button>
                    <button type="button" onClick={() => setThemeMode(themeMode === "light" ? "dark" : "light")}>
                      テーマ: {themeMode}
                    </button>
                  </div>
                  <div className="action-row" style={{ flexWrap: "wrap", marginTop: "8px" }}>
                    {latestDesign.candidates.map((cand) => {
                      const isSel = latestDesign.selectedCandidateId === cand.candidateId;
                      return (
                        <div
                          key={cand.candidateId}
                          className="card"
                          data-testid={`design-candidate-${cand.candidateId}`}
                          style={{ flex: "1 1 180px", padding: "8px" }}
                        >
                          <div>
                            <strong>{cand.label}</strong>
                            {latestDesign.recommendedCandidateId === cand.candidateId && " [推奨]"}
                            {isSel && " [選択中]"}
                          </div>
                          <div className="muted">Fixture: {cand.fixtureRef}</div>
                          <div className="muted">
                            {viewportMode === "desktop" ? cand.desktopThumbRef : cand.mobileThumbRef} ({themeMode})
                          </div>
                          <p>{cand.summary}</p>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void onSelectDesignCandidate(
                                activeCycle.id,
                                latestDesign.designRevision,
                                cand.candidateId,
                              )
                            }
                          >
                            {isSel ? "選択済み" : "この候補を選択"}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                  <label className="field-label" style={{ marginTop: "8px" }}>
                    Demo レビューコメント
                    <input
                      aria-label="Demoレビューコメント"
                      value={feedback}
                      onChange={(e) => setFeedback(e.target.value)}
                      placeholder="修正要望や確認メモ"
                      disabled={busy}
                    />
                  </label>
                  <div className="action-row">
                    <button
                      type="button"
                      disabled={
                        busy ||
                        !latestDesign.selectedCandidateId ||
                        !latestDesign.demoSnapshotDigest ||
                        !latestDesign.demoRenderArtifactId
                      }
                      title={
                        !latestDesign.demoRenderArtifactId
                          ? "レンダリング済み Demo 証跡 (demoRenderArtifactId) が未紐付けのため承認できません"
                          : undefined
                      }
                      onClick={() =>
                        void onDecideDemo(
                          activeCycle.id,
                          latestDesign.designRevision,
                          "APPROVED",
                          latestDesign.demoSnapshotDigest ?? "",
                          feedback || undefined,
                        )
                      }
                    >
                      Demo を承認 (APPROVED)
                    </button>
                    <button
                      type="button"
                      disabled={busy || !latestDesign.demoSnapshotDigest}
                      onClick={() =>
                        void onDecideDemo(
                          activeCycle.id,
                          latestDesign.designRevision,
                          "REVISION_REQUESTED",
                          latestDesign.demoSnapshotDigest ?? "",
                          feedback || undefined,
                        )
                      }
                    >
                      修正依頼
                    </button>
                    <button
                      type="button"
                      disabled={busy || !latestDesign.demoSnapshotDigest}
                      onClick={() =>
                        void onDecideDemo(
                          activeCycle.id,
                          latestDesign.designRevision,
                          "REJECTED",
                          latestDesign.demoSnapshotDigest ?? "",
                          feedback || undefined,
                        )
                      }
                    >
                      却下
                    </button>
                  </div>
                </div>
              )}
            </section>

            <section className="sub-section" data-testid="dev-debug-findings">
              <h4>Browser Debug 証跡 &amp; Reproduction Lab (DEV-06 / DEV-12)</h4>
              {debugFindings.length === 0 ? (
                <p className="muted">Debug 証跡はまだありません（CDP URL・機密情報は非公開）。</p>
              ) : (
                <ul className="item-list">
                  {debugFindings.map((f) => (
                    <li key={f.id} data-testid={`debug-finding-${f.id}`}>
                      <strong>{f.status}</strong> — <code>{f.sourceUrlRedacted}</code> (Console:{" "}
                      {f.consoleErrors.length}, Net: {f.networkErrors.length}, Layout: {f.layoutIssues.length})
                      {f.reproTestId && (
                        <div className="muted">
                          Repro: {f.reproTestId} (Before FAIL: {f.reproBeforeFailDigest?.slice(0, 10) ?? "-"} / After
                          PASS: {f.reproAfterPassDigest?.slice(0, 10) ?? "-"})
                        </div>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>
        )}

        <section className="sub-section" data-testid="dev-pr-records">
          <h4>PR 統合・PR Guardian 状態 (DEV-05 / DEV-11)</h4>
          {prRecords.length === 0 ? (
            <p className="muted">選択中プロジェクトの PR レコードはありません。</p>
          ) : (
            <ul className="item-list">
              {prRecords.map((pr) => (
                <li key={pr.id} data-testid={`dev-pr-${pr.id}`}>
                  <div>
                    <strong>{pr.repository}</strong>#{pr.prNumber ?? "?"} (<code>{pr.branch}</code>) — Effect:{" "}
                    <code>{pr.effectStatus}</code> / CI: <code>{pr.ciState}</code> / Repair: {pr.repairAttempts}/
                    {pr.maxRepairAttempts}
                  </div>
                  <div className="action-row">
                    {(pr.effectStatus === "EFFECT_UNKNOWN" || pr.effectStatus === "PENDING") && (
                      <button type="button" disabled={busy} onClick={() => void onReconcilePr(pr.id)}>
                        Reconcile (照合)
                      </button>
                    )}
                    {pr.effectStatus === "CONFIRMED" && pr.prNumber && (
                      <button type="button" disabled={busy} onClick={() => void onGuardianCheckPr(pr.id)}>
                        PR Guardian CI 点検
                      </button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}
