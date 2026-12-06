import { useState } from "react";
import type {
  ConnectorOAuthStartResult,
  ConnectorProviderItem,
  ConnectorTestResult,
} from "../api/client";

type Props = {
  authenticated: boolean;
  busy: boolean;
  enabled: boolean;
  disabledReason: string | null;
  vaultConfigured?: boolean;
  vaultDisabledReason?: string | null;
  oauthEnabled: boolean;
  oauthDisabledReason: string | null;
  providers: ConnectorProviderItem[];
  oauthStartByProvider: Record<string, ConnectorOAuthStartResult>;
  testResultByProvider: Record<string, ConnectorTestResult>;
  onStageProvider: (providerId: string) => Promise<boolean>;
  onReviewProvider: (
    providerId: string,
    version: string,
    expectedDigest: string,
    approved: boolean,
    tosApproved: boolean,
  ) => Promise<boolean>;
  onActivateProvider: (
    providerId: string,
    version: string,
    expectedDigest: string,
    expectedRevision: number,
  ) => Promise<boolean>;
  onPublishProvider: (
    providerId: string,
    version: string,
    expectedDigest: string,
    expectedRevision: number,
  ) => Promise<boolean>;
  onEnableProvider: (providerId: string) => Promise<boolean>;
  onDisableProvider: (providerId: string) => Promise<boolean>;
  onRevokeProvider: (providerId: string) => Promise<boolean>;
  onTestProvider: (providerId: string, operationId?: string) => Promise<boolean>;
  onStartOAuth: (
    providerId: string,
    redirectUri: string,
    requestedScopes: string[],
  ) => Promise<boolean>;
  onCompleteOAuth: (
    providerId: string,
    state: string,
    code: string,
    redirectUri: string,
  ) => Promise<boolean>;
  onBindApiKey: (
    providerId: string,
    apiKey: string,
    headerName: string,
    headerPrefix: string,
    grantedScopes: string[],
  ) => Promise<boolean>;
};

export default function ConnectorPanel({
  authenticated,
  busy,
  enabled,
  disabledReason,
  vaultConfigured = true,
  vaultDisabledReason = null,
  oauthEnabled,
  oauthDisabledReason,
  providers,
  oauthStartByProvider,
  testResultByProvider,
  onStageProvider,
  onReviewProvider,
  onActivateProvider,
  onPublishProvider,
  onEnableProvider,
  onDisableProvider,
  onRevokeProvider,
  onTestProvider,
  onStartOAuth,
  onCompleteOAuth,
  onBindApiKey,
}: Props) {
  const [apiKeys, setApiKeys] = useState<Record<string, string>>({});
  const [headerNames, setHeaderNames] = useState<Record<string, string>>({});
  const [headerPrefixes, setHeaderPrefixes] = useState<Record<string, string>>({});
  const [redirectUris, setRedirectUris] = useState<Record<string, string>>({});
  const [oauthCodes, setOauthCodes] = useState<Record<string, string>>({});
  const [oauthStates, setOauthStates] = useState<Record<string, string>>({});
  const [selectedOps, setSelectedOps] = useState<Record<string, string>>({});

  return (
    <div className="console-grid" data-testid="connector-panel">
      <div className="panel">
        <div className="row-between">
          <h2>Connector Framework (Read-only &amp; Sentinel Egress)</h2>
          <span
            className={`badge ${oauthEnabled ? "badge-ok" : "badge-warn"}`}
            data-testid="connectors-oauth-badge"
          >
            {oauthEnabled ? "OAuth/Sentinel Ready" : `OAuth Disabled (${oauthDisabledReason ?? "UNWIRED"})`}
          </span>
        </div>
        <p className="muted">
          静的マニフェスト検証と Sentinel Forward Proxy 経由のみ許可されます。生トークン・Cookie はブラウザや
          Evidence に保存・表示されません。
        </p>
        {!enabled && (
          <div className="banner" data-testid="connectors-disabled-banner">
            Connector Framework は現在無効です ({disabledReason ?? "CONNECTORS_DISABLED"})。
          </div>
        )}
        {enabled && !vaultConfigured && (
          <div className="banner banner-error" data-testid="connectors-vault-disabled-banner">
            Connector Vault 暗号鍵が未設定のため資格情報保存・OAuth は利用できません (
            {vaultDisabledReason ?? "CONNECTOR_VAULT_KEY_MISSING"})。
          </div>
        )}
        {enabled && !oauthEnabled && (
          <div className="banner banner-error" data-testid="connectors-oauth-disabled-banner">
            OAuth / 接続テストは制御許可または鍵設定が不足しているため無効です (
            {oauthDisabledReason ?? "PERMIT_ISSUER_UNWIRED"})。
          </div>
        )}
        <ul className="compact-list">
          {providers.map((p) => {
            const oauthStart = oauthStartByProvider[p.providerId];
            const testResult = testResultByProvider[p.providerId];
            const defaultRedirect =
              p.allowedRedirectUris?.[0] ?? "https://localhost/v1/connectors/oauth/callback";
            const redirectUri = redirectUris[p.providerId] ?? defaultRedirect;
            const defaultScopes = p.allowedScopes?.length
              ? p.allowedScopes
              : p.operations.map((o) => o.scope);
            const supportsOAuth = Boolean(p.oauthSupported) || p.connection.credentialType === "oauth2";
            const supportsApiKey =
              p.connection.credentialType === "api_key" ||
              p.operations.some((o) => o.credentialType === "api_key");
            const selectedOp = selectedOps[p.providerId] ?? p.operations[0]?.operationId ?? "";

            return (
              <li key={p.providerId} className="panel" data-testid={`connector-${p.providerId}`}>
                <div className="row-between">
                  <span>
                    <strong>{p.displayName}</strong> ({p.providerId} v{p.version})
                  </span>
                  <span className="badge">{p.eligibility}</span>
                </div>
                <p className="muted">
                  origin={p.origin} · stage={p.stage} · rev={p.activationRevision} · status={p.connection.status} ·
                  tosApproved={String(p.tosApproved)}
                </p>
                <div className="row-gap" data-testid={`connector-separation-${p.providerId}`}>
                  <span
                    className={`badge ${
                      p.stage === "published" && p.connection.enabled && p.tosApproved && p.eligibility === "ready"
                        ? "badge-ok"
                        : "badge-warn"
                    }`}
                  >
                    Agent 実 Tool (connector_invoke_readonly / Read-only 限定):{" "}
                    {p.stage === "published" && p.connection.enabled && p.tosApproved && p.eligibility === "ready"
                      ? "利用可"
                      : `停止 (${p.eligibility})`}
                  </span>
                  <span className="badge">
                    UI 接続テスト: {testResult ? (testResult.ok ? "直近 OK" : `失敗 (${testResult.errorCode ?? testResult.status})`) : (p.connection.lastHealthAt ? `最終確認 ${p.connection.lastHealthAt}` : "未実施")}
                  </span>
                </div>
                {p.connection.credentialRef && (
                  <p className="muted">credentialRef={p.connection.credentialRef}</p>
                )}
                {p.connection.grantedScopes.length > 0 && (
                  <p className="muted">scopes={p.connection.grantedScopes.join(", ")}</p>
                )}
                {p.connection.lastErrorCode && (
                  <p className="muted">lastError={p.connection.lastErrorCode}</p>
                )}

                <div className="inline-form">
                  {p.stage === "not_staged" && (
                    <button
                      type="button"
                      disabled={!authenticated || !enabled || busy}
                      onClick={() => void onStageProvider(p.providerId)}
                    >
                      Stage
                    </button>
                  )}
                  {p.stage === "staged" && (
                    <button
                      type="button"
                      disabled={!authenticated || !enabled || busy}
                      onClick={() =>
                        void onReviewProvider(p.providerId, p.version, p.manifestDigest, true, true)
                      }
                    >
                      Review (Approve)
                    </button>
                  )}
                  {(p.stage === "reviewed" || p.stage === "disabled") && (
                    <button
                      type="button"
                      disabled={!authenticated || !enabled || busy}
                      onClick={() =>
                        void onActivateProvider(
                          p.providerId,
                          p.version,
                          p.manifestDigest,
                          p.activationRevision,
                        )
                      }
                    >
                      Activate
                    </button>
                  )}
                  {p.stage === "activated" && (
                    <button
                      type="button"
                      disabled={!authenticated || !enabled || busy}
                      onClick={() =>
                        void onPublishProvider(
                          p.providerId,
                          p.version,
                          p.manifestDigest,
                          p.activationRevision,
                        )
                      }
                    >
                      Publish
                    </button>
                  )}
                  {p.connection.enabled ? (
                    <button
                      type="button"
                      disabled={!authenticated || !enabled || busy}
                      onClick={() => void onDisableProvider(p.providerId)}
                    >
                      Disable
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={!authenticated || !enabled || busy}
                      onClick={() => void onEnableProvider(p.providerId)}
                    >
                      Enable
                    </button>
                  )}
                  {p.operations.length > 0 && (
                    <select
                      aria-label={`${p.providerId} test operation`}
                      value={selectedOp}
                      onChange={(e) =>
                        setSelectedOps((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                      }
                    >
                      {p.operations.map((op) => (
                        <option key={op.operationId} value={op.operationId}>
                          {op.operationId} ({op.method})
                        </option>
                      ))}
                    </select>
                  )}
                  <button
                    type="button"
                    disabled={!authenticated || !enabled || !oauthEnabled || busy}
                    onClick={() => void onTestProvider(p.providerId, selectedOp || undefined)}
                  >
                    Test Connection
                  </button>
                  <button
                    type="button"
                    className="danger-btn"
                    disabled={!authenticated || !enabled || busy}
                    onClick={() => void onRevokeProvider(p.providerId)}
                  >
                    Revoke
                  </button>
                </div>

                {testResult && (
                  <div
                    className={`banner ${testResult.ok ? "" : "banner-error"}`}
                    data-testid={`connector-test-result-${p.providerId}`}
                  >
                    Test ({testResult.operationId}): ok={String(testResult.ok)} · status={testResult.status}
                    {testResult.errorCode ? ` · error=${testResult.errorCode}` : ""} · checkedAt=
                    {testResult.checkedAt}
                  </div>
                )}

                {supportsApiKey && (
                  <form
                    className="inline-form"
                    onSubmit={(e) => {
                      e.preventDefault();
                      const raw = apiKeys[p.providerId] ?? "";
                      if (!raw.trim()) return;
                      const hdr = headerNames[p.providerId] ?? "Authorization";
                      const pfx = headerPrefixes[p.providerId] ?? "Bearer ";
                      void onBindApiKey(p.providerId, raw, hdr, pfx, defaultScopes).then((ok) => {
                        if (ok) {
                          setApiKeys((prev) => ({ ...prev, [p.providerId]: "" }));
                        }
                      });
                    }}
                  >
                    <input
                      type="password"
                      autoComplete="off"
                      placeholder="API Key (Vault暗号化保存)"
                      value={apiKeys[p.providerId] ?? ""}
                      onChange={(e) =>
                        setApiKeys((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                      }
                    />
                    <input
                      type="text"
                      placeholder="Header (e.g. Authorization)"
                      value={headerNames[p.providerId] ?? "Authorization"}
                      onChange={(e) =>
                        setHeaderNames((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                      }
                    />
                    <input
                      type="text"
                      placeholder="Prefix (e.g. Bearer )"
                      value={headerPrefixes[p.providerId] ?? "Bearer "}
                      onChange={(e) =>
                        setHeaderPrefixes((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                      }
                    />
                    <button type="submit" disabled={!authenticated || !enabled || busy}>
                      Bind API Key
                    </button>
                  </form>
                )}

                {supportsOAuth && (
                  <div data-testid={`connector-oauth-${p.providerId}`}>
                    <div className="inline-form">
                      <input
                        type="text"
                        placeholder="Redirect URI"
                        value={redirectUri}
                        onChange={(e) =>
                          setRedirectUris((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                        }
                      />
                      <button
                        type="button"
                        disabled={!authenticated || !enabled || !oauthEnabled || busy}
                        onClick={() => void onStartOAuth(p.providerId, redirectUri, defaultScopes)}
                      >
                        Start OAuth (PKCE)
                      </button>
                    </div>
                    {oauthStart && (
                      <div className="banner" data-testid={`connector-oauth-start-${p.providerId}`}>
                        <div>
                          PKCE ({oauthStart.codeChallengeMethod}) · expiresAt={oauthStart.expiresAt}
                        </div>
                        <div>
                          <a href={oauthStart.authorizationUrl} target="_blank" rel="noreferrer">
                            Open Authorization URL
                          </a>{" "}
                          · state={oauthStart.state}
                        </div>
                      </div>
                    )}
                    <form
                      className="inline-form"
                      onSubmit={(e) => {
                        e.preventDefault();
                        const st = oauthStates[p.providerId] ?? oauthStart?.state ?? "";
                        const cd = oauthCodes[p.providerId] ?? "";
                        if (!st.trim() || !cd.trim()) return;
                        void onCompleteOAuth(p.providerId, st.trim(), cd.trim(), redirectUri).then(
                          (ok) => {
                            if (ok) {
                              setOauthCodes((prev) => ({ ...prev, [p.providerId]: "" }));
                            }
                          },
                        );
                      }}
                    >
                      <input
                        type="text"
                        placeholder="OAuth state"
                        value={oauthStates[p.providerId] ?? oauthStart?.state ?? ""}
                        onChange={(e) =>
                          setOauthStates((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                        }
                      />
                      <input
                        type="password"
                        autoComplete="off"
                        placeholder="Authorization code"
                        value={oauthCodes[p.providerId] ?? ""}
                        onChange={(e) =>
                          setOauthCodes((prev) => ({ ...prev, [p.providerId]: e.target.value }))
                        }
                      />
                      <button
                        type="submit"
                        disabled={!authenticated || !enabled || !oauthEnabled || busy}
                      >
                        Complete OAuth Callback
                      </button>
                    </form>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      </div>
    </div>
  );
}
