import { useCallback, useEffect, useState } from "react";
import { ApiClientError, type SessionInfo, type SystemStatusResponse } from "../api/client";
import AuthSessionBar from "./AuthSessionBar";

type Props = {
  session: SessionInfo | null;
  authBusy: boolean;
  apiFetch: <T>(path: string, init?: RequestInit) => Promise<T>;
  onLogin: (token: string) => Promise<boolean>;
  onLogout: () => Promise<void>;
  onRefreshSession: () => Promise<boolean>;
};

function stateBadgeClass(state: string): string {
  if (state === "READY_DEV" || state === "READY_FOR_ACTIVATION" || state === "VERIFIED_LIVE" || state === "READY") {
    return "badge badge-ok";
  }
  if (state === "DEGRADED" || state === "BLOCKED" || state === "CRITICAL" || state === "HIGH") {
    return "badge badge-warn";
  }
  return "badge badge-info";
}

function formatMiB(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "計測不可";
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

export default function SettingsView({
  session,
  authBusy,
  apiFetch,
  onLogin,
  onLogout,
  onRefreshSession,
}: Props) {
  const [status, setStatus] = useState<SystemStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadStatus = useCallback(async () => {
    if (!session?.authenticated) {
      setStatus(null);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<SystemStatusResponse>("/v1/system/status");
      setStatus(res);
    } catch (err) {
      setError(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setLoading(false);
    }
  }, [apiFetch, session?.authenticated]);

  useEffect(() => {
    if (!session?.authenticated) {
      setStatus(null);
      setError(null);
      return;
    }
    void loadStatus();
  }, [session?.authenticated, loadStatus]);

  return (
    <div className="console" data-testid="settings-view">
      <AuthSessionBar
        session={session}
        busy={authBusy}
        onLogin={onLogin}
        onLogout={onLogout}
        onRefresh={async () => {
          const ok = await onRefreshSession();
          if (ok) await loadStatus();
          return ok;
        }}
      />

      {!session?.authenticated ? (
        <div className="panel">
          <h2>システム状態と設定の確認</h2>
          <p className="muted">
            認証後に、DB スキーマ整合、Model Provider 稼働状況、資源制限、各機能の有効/未接続状態（secret-free）を確認できます。
          </p>
        </div>
      ) : (
        <>
          <div className="panel">
            <div className="row-between">
              <h2>システム状態（Secret-Free / 読み取り専用）</h2>
              <button
                type="button"
                className="secondary-btn"
                disabled={loading}
                onClick={() => void loadStatus()}
                data-testid="settings-refresh-btn"
              >
                {loading ? "更新中..." : "状態を再取得"}
              </button>
            </div>
            <p className="muted">
              この画面はシステムの実状態をそのまま投影します（許可や権限の付与・実行承認は行いません）。
              ホスト設定やインフラ制御は一般ユーザー UI からは操作できず、管理者が <code>aiagent-ops</code> CLI で管理します。
            </p>
            {error && (
              <div className="banner banner-error" role="alert">
                取得エラー: {error}
              </div>
            )}
          </div>

          {loading && !status && (
            <div className="panel">
              <p className="muted">システム状態を読み込み中です...</p>
            </div>
          )}

          {status && (
            <>
              <div className="console-grid">
                <div className="panel" data-testid="settings-env-panel">
                  <h2>環境・DB スキーマ整合</h2>
                  <dl className="kv-list">
                    <dt>Profile</dt>
                    <dd>
                      <span className={status.isProduction ? "badge badge-ok" : "badge badge-info"}>
                        {status.profile}
                      </span>{" "}
                      ({status.environmentLabel})
                    </dd>
                    <dt>Operator 制御</dt>
                    <dd>{status.operatorControlsAvailable ? "有効" : "無効（ユーザーUIでは非公開）"}</dd>
                    <dt>DB 接続</dt>
                    <dd>{status.schema.dbReachable ? "接続済み" : "未接続"}</dd>
                    <dt>Schema Version</dt>
                    <dd>
                      DB v{status.schema.schemaVersion ?? "?"} / App v{status.schema.appSchemaVersion}{" "}
                      <span className={status.schema.compatible ? "badge badge-ok" : "badge badge-warn"}>
                        {status.schema.compatible ? "COMPATIBLE" : `INCOMPATIBLE (${status.schema.reason})`}
                      </span>
                    </dd>
                    <dt>Restore Incarnation</dt>
                    <dd>{status.schema.restoreIncarnation ?? "-"}</dd>
                    <dt>Dispatch Paused</dt>
                    <dd>{status.schema.dispatchPaused ? "PAUSED" : "ACTIVE"}</dd>
                  </dl>
                </div>

                <div className="panel" data-testid="settings-resources-panel">
                  <h2>資源ガバナンス・メモリ健全性</h2>
                  <dl className="kv-list">
                    <dt>Resource Profile</dt>
                    <dd>
                      {status.resources.resourceProfile} (Security: {status.resources.securityProfile})
                    </dd>
                    <dt>Pressure Level</dt>
                    <dd>
                      <span className={stateBadgeClass(status.resources.pressureLevel)}>
                        {status.resources.pressureLevel}
                      </span>
                      {status.resources.draining && " · DRAINING"}
                      {status.resources.blocked && ` · BLOCKED (${status.resources.blockReason ?? "UNKNOWN"})`}
                    </dd>
                    <dt>Memory (RSS / Cgroup)</dt>
                    <dd>
                      RSS {formatMiB(status.resources.memory.processRssBytes)} / Cgroup{" "}
                      {formatMiB(status.resources.memory.currentBytes)} / 予算{" "}
                      {status.resources.memory.budgetMib} MiB ({status.resources.memory.source})
                    </dd>
                    <dt>DB Pool Max</dt>
                    <dd>
                      API: {status.resources.pools.dbPoolMax} / Checkpointer:{" "}
                      {status.resources.pools.checkpointerPoolMax}
                    </dd>
                    <dt>Leak Monitor</dt>
                    <dd>
                      {status.resources.leakMonitor.suspected
                        ? `警告: ${status.resources.leakMonitor.reason ?? "増加傾向"}`
                        : `正常 (処理ジョブ数: ${status.resources.leakMonitor.jobsProcessed})`}
                    </dd>
                    <dt>Feasibility</dt>
                    <dd>
                      {status.resources.feasibility.feasible ? "適合" : "要確認"} —{" "}
                      {status.resources.feasibility.reason} (推奨: {status.resources.feasibility.recommendedProfile})
                    </dd>
                  </dl>
                </div>
              </div>

              <div className="console-grid">
                <div className="panel" data-testid="settings-models-panel">
                  <h2>Model Gateway・Provider 状態</h2>
                  <div className="meta-row" style={{ marginBottom: 10 }}>
                    <span>
                      Gateway:{" "}
                      <span className={status.models.gatewayConnected ? "badge badge-ok" : "badge badge-warn"}>
                        {status.models.gatewayConnected ? "CONNECTED" : status.models.status}
                      </span>
                    </span>
                    <span>Mode: {status.models.mode}</span>
                    {status.models.reason && <span>理由: {status.models.reason}</span>}
                  </div>
                  {status.models.providers.length === 0 ? (
                    <p className="muted">接続済み Provider 情報はありません（{status.models.reason ?? "UNWIRED"}）。</p>
                  ) : (
                    <ul className="compact-list">
                      {status.models.providers.map((p) => (
                        <li key={p.providerId} className="card-subtle">
                          <div className="row-between">
                            <strong>
                              {p.providerId} ({p.kind})
                            </strong>
                            <span className={stateBadgeClass(p.status)}>{p.status}</span>
                          </div>
                          <div className="meta-row">
                            {p.circuitBreaker && <span>Breaker: {p.circuitBreaker}</span>}
                            {p.reason && <span>理由: {p.reason}</span>}
                          </div>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>

                <div className="panel" data-testid="settings-workers-panel">
                  <h2>バックグラウンド Worker 状態</h2>
                  <div className="meta-row" style={{ marginBottom: 10 }}>
                    <span>稼働中: {status.workers.runningCount}</span>
                    <span>縮退: {status.workers.degradedCount}</span>
                    <span>停止: {status.workers.stoppedCount}</span>
                  </div>
                  {status.workers.eventWorkers.length === 0 ? (
                    <p className="muted">登録されている Event Worker ハートビートはありません（手動/API のみ、または未起動）。</p>
                  ) : (
                    <ul className="compact-list">
                      {status.workers.eventWorkers.map((w) => (
                        <li key={w.workerId} className="card-subtle">
                          <div className="row-between">
                            <strong>
                              {w.workerId} ({w.processRole})
                            </strong>
                            <span className={stateBadgeClass(w.mode.toUpperCase())}>{w.mode}</span>
                          </div>
                          <div className="meta-row">
                            <span>遅延: {w.lagSeconds.toFixed(1)}s</span>
                            <span>保留: {w.pendingCount}</span>
                            <span>処理済: {w.processedCount}</span>
                            <span>エラー: {w.errorCount}</span>
                          </div>
                          {w.lastError && <div className="muted">最終エラー: {w.lastError}</div>}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>

              <div className="panel" data-testid="settings-features-panel">
                <h2>機能可用性マトリクス（DISABLED / UNWIRED / DEGRADED / READY）</h2>
                <ul className="compact-list">
                  {status.features.map((f) => (
                    <li key={f.feature} className="card-subtle">
                      <div className="row-between">
                        <strong>{f.feature}</strong>
                        <span className={stateBadgeClass(f.state)}>{f.state}</span>
                      </div>
                      <div className="meta-row">
                        <span>理由: {f.reason}</span>
                        <span>設定: {f.envFlag}</span>
                        <span>本番許可: {f.productionAllowed ? "可（要承認/前提充足）" : "本番既定無効"}</span>
                      </div>
                    </li>
                  ))}
                </ul>
              </div>

              {status.recoveryHints.length > 0 && (
                <div className="panel" data-testid="settings-recovery-panel">
                  <h2>未接続・縮退コンポーネントの復旧手順</h2>
                  <ul className="compact-list">
                    {status.recoveryHints.map((h, i) => (
                      <li key={`${h.component}-${i}`} className="card-subtle">
                        <div className="row-between">
                          <strong>{h.component}</strong>
                          <span className={stateBadgeClass(h.state)}>{h.state} ({h.reason})</span>
                        </div>
                        <p className="muted" style={{ margin: "6px 0 0" }}>
                          {h.remediation}
                        </p>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}
