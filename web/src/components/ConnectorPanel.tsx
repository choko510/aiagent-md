import type { ConnectorProviderItem } from "../api/client";

type Props = {
  authenticated: boolean;
  busy: boolean;
  enabled: boolean;
  disabledReason: string | null;
  providers: ConnectorProviderItem[];
  onStageProvider: (providerId: string) => Promise<boolean>;
  onEnableProvider: (providerId: string) => Promise<boolean>;
  onDisableProvider: (providerId: string) => Promise<boolean>;
  onRevokeProvider: (providerId: string) => Promise<boolean>;
  onTestProvider: (providerId: string) => Promise<boolean>;
};

export default function ConnectorPanel({
  authenticated,
  busy,
  enabled,
  disabledReason,
  providers,
  onStageProvider,
  onEnableProvider,
  onDisableProvider,
  onRevokeProvider,
  onTestProvider,
}: Props) {
  return (
    <div className="console-grid" data-testid="connector-panel">
      <div className="panel">
        <h2>Connector Framework (Read-only & Sentinel Egress)</h2>
        <p className="muted">
          静的マニフェスト検証と Sentinel Forward Proxy 経由のみ許可されます。生トークン・Cookie はブラウザや
          Evidence に保存・表示されません。
        </p>
        {!enabled && (
          <div className="banner" data-testid="connectors-disabled-banner">
            Connector Framework は現在無効です ({disabledReason ?? "CONNECTORS_DISABLED"})。
          </div>
        )}
        <ul className="compact-list">
          {providers.map((p) => (
            <li key={p.providerId} className="panel" data-testid={`connector-${p.providerId}`}>
              <div className="row-between">
                <span>
                  <strong>{p.displayName}</strong> ({p.providerId} v{p.version})
                </span>
                <span className="badge">{p.eligibility}</span>
              </div>
              <p className="muted">
                origin={p.origin} · stage={p.stage} · status={p.connection.status} · tosApproved=
                {String(p.tosApproved)}
              </p>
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
                <button
                  type="button"
                  disabled={!authenticated || !enabled || busy}
                  onClick={() => void onTestProvider(p.providerId)}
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
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}
