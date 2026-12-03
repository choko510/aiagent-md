import { useState } from "react";
import type {
  DeviceCapabilitiesItem,
  DeviceConsentItem,
  DeviceDispatchItem,
  DeviceItem,
} from "../api/client";

const CAPABILITY_OPTIONS = [
  "desktop_enumerate",
  "desktop_capture_roi",
  "desktop_ocr",
  "desktop_save",
  "desktop_cloud_send",
  "desktop_input",
  "cua_action",
  "chrome_action",
  "build_recipe",
  "android_adb",
] as const;

type Props = {
  capabilities: DeviceCapabilitiesItem | null;
  devices: DeviceItem[];
  selectedDeviceId: string | null;
  selectedDevice: DeviceItem | null;
  consents: DeviceConsentItem[];
  dispatches: DeviceDispatchItem[];
  unknownCount: number;
  busy: boolean;
  onRefresh: () => Promise<boolean>;
  onSelectDevice: (deviceId: string) => Promise<void>;
  onStartPairing: (displayName: string, origin: string) => Promise<{
    pairingId: string;
    deviceId: string;
    pairingTokenHex: string;
  } | null>;
  onApprovePairing: (pairingId: string, verificationCode: string) => Promise<boolean>;
  onUpdateConsent: (
    deviceId: string,
    capabilityKind: string,
    granted: boolean,
    targetScope: Record<string, unknown>,
    ttlSeconds: number,
  ) => Promise<boolean>;
  onControlDevice: (
    deviceId: string,
    action: "pause" | "resume" | "emergency-stop" | "revoke",
  ) => Promise<boolean>;
};

export default function DeviceControlPanel({
  capabilities,
  devices,
  selectedDeviceId,
  selectedDevice,
  consents,
  dispatches,
  unknownCount,
  busy,
  onRefresh,
  onSelectDevice,
  onStartPairing,
  onApprovePairing,
  onUpdateConsent,
  onControlDevice,
}: Props) {
  const [displayName, setDisplayName] = useState("Windows Desktop Client");
  const [origin, setOrigin] = useState("https://localhost");
  const [startedPair, setStartedPair] = useState<{
    pairingId: string;
    deviceId: string;
    pairingTokenHex: string;
  } | null>(null);
  const [approvePairId, setApprovePairId] = useState("");
  const [verificationCode, setVerificationCode] = useState("");
  const [capKind, setCapKind] = useState<string>("desktop_enumerate");
  const [ttlSeconds, setTtlSeconds] = useState(1800);
  const [scopeText, setScopeText] = useState('{"allowedWindowIdentities":["notepad.exe"]}');
  const [scopeError, setScopeError] = useState<string | null>(null);
  const [emergencyDeviceId, setEmergencyDeviceId] = useState("");

  const managementDisabled = capabilities?.managementAvailable === false;
  const effectiveState =
    capabilities?.state ??
    (capabilities?.enabled
      ? "READY_DEV"
      : capabilities?.realDriversFlagEnabled && !capabilities?.realDriversWired
        ? "UNWIRED"
        : "DISABLED");
  const statusLabel =
    effectiveState === "READY_DEV"
      ? `READY_DEV (${capabilities?.mode ?? "live_relay"})`
      : effectiveState === "UNWIRED"
        ? "UNWIRED (relay未接続)"
        : "DISABLED (default-off)";

  const loadConsentIntoEditor = (c: DeviceConsentItem) => {
    setCapKind(c.capabilityKind);
    setScopeText(JSON.stringify(c.targetScope ?? {}));
    setScopeError(null);
  };

  const handleConsentSubmit = async (granted: boolean) => {
    if (!selectedDeviceId) return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(scopeText);
    } catch {
      setScopeError("targetScope は有効な JSON オブジェクトである必要があります。");
      return;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      setScopeError("targetScope は JSON オブジェクトのみ指定できます。");
      return;
    }
    setScopeError(null);
    await onUpdateConsent(
      selectedDeviceId,
      capKind,
      granted,
      parsed as Record<string, unknown>,
      ttlSeconds,
    );
  };

  return (
    <div className="panel" data-testid="device-control-panel">
      <div className="panel-header">
        <h2>Local Device Control（実機ドライバ・同意・緊急停止）</h2>
        <button type="button" onClick={() => void onRefresh()} disabled={busy}>
          更新
        </button>
      </div>

      <p className="muted">
        実機ドライバ状態:{" "}
        <strong>{statusLabel}</strong>
        {capabilities
          ? ` · wired=${String(Boolean(capabilities.realDriversWired))} · flag=${String(Boolean(capabilities.realDriversFlagEnabled))} · mgmt=${String(capabilities.managementAvailable ?? true)} · reason=${capabilities.reason} · profile=${capabilities.profile}`
          : ""}
        {" · "}productionReady={String(capabilities?.productionReady ?? false)}
      </p>

      {managementDisabled && (
        <div className="warning-banner" role="status">
          production プロファイルではペアリング・同意変更・端末一覧は停止されています（503）。既存端末の緊急停止 / 失効のみ実行できます。
          <div className="form-row">
            <label>
              対象 deviceId (UUID)
              <input
                value={emergencyDeviceId}
                onChange={(e) => setEmergencyDeviceId(e.target.value)}
                placeholder="paired device UUID"
              />
            </label>
            <button
              type="button"
              className="danger"
              disabled={busy || !emergencyDeviceId.trim()}
              onClick={() => void onControlDevice(emergencyDeviceId.trim(), "emergency-stop")}
            >
              緊急停止 (Emergency Stop)
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy || !emergencyDeviceId.trim()}
              onClick={() => void onControlDevice(emergencyDeviceId.trim(), "revoke")}
            >
              端末失効 (Revoke)
            </button>
          </div>
        </div>
      )}

      {unknownCount > 0 && (
        <div className="warning-banner" role="alert">
          UNKNOWN 状態の操作が {unknownCount} 件あります。安全のため自動再試行はされません。端末側ジャーナルを確認してください。
        </div>
      )}

      <div className="grid-two">
        <div>
          <h3>端末ペアリング開始 / 検証コード承認</h3>
          <div className="form-row">
            <label>
              表示名
              <input
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                maxLength={128}
              />
            </label>
            <label>
              接続 Origin
              <input
                value={origin}
                onChange={(e) => setOrigin(e.target.value)}
                maxLength={256}
              />
            </label>
            <button
              type="button"
              disabled={busy || managementDisabled || !displayName.trim()}
              onClick={async () => {
                const res = await onStartPairing(displayName.trim(), origin.trim());
                if (res) {
                  setStartedPair(res);
                  setApprovePairId(res.pairingId);
                }
              }}
            >
              ペアリング開始
            </button>
          </div>
          {startedPair && (
            <div className="meta-box">
              <div>pairingId: <code>{startedPair.pairingId}</code></div>
              <div>deviceId: <code>{startedPair.deviceId}</code></div>
              <div>ワンタイム pairingTokenHex (再表示不可): <code>{startedPair.pairingTokenHex}</code></div>
            </div>
          )}

          <div className="form-row">
            <label>
              pairingId
              <input
                value={approvePairId}
                onChange={(e) => setApprovePairId(e.target.value)}
                placeholder="pairing UUID"
              />
            </label>
            <label>
              検証コード (6桁)
              <input
                value={verificationCode}
                onChange={(e) => setVerificationCode(e.target.value)}
                placeholder="123456"
              />
            </label>
            <button
              type="button"
              disabled={busy || managementDisabled || !approvePairId.trim() || !verificationCode.trim()}
              onClick={() => void onApprovePairing(approvePairId.trim(), verificationCode.trim())}
            >
              ペアリング承認
            </button>
          </div>
        </div>

        <div>
          <h3>登録済み端末 ({devices.length})</h3>
          {devices.length === 0 ? (
            <p className="muted">ペアリング済み端末はありません。</p>
          ) : (
            <ul className="compact-list">
              {devices.map((dev) => (
                <li key={dev.deviceId}>
                  <button
                    type="button"
                    className={dev.deviceId === selectedDeviceId ? "active" : ""}
                    onClick={() => void onSelectDevice(dev.deviceId)}
                  >
                    {dev.displayName} ({dev.deviceId.slice(0, 8)}…) —{" "}
                    {dev.revoked
                      ? "REVOKED"
                      : dev.emergencyStopped
                        ? "EMERGENCY_STOPPED"
                        : dev.paused
                          ? "PAUSED"
                          : dev.online
                            ? "ONLINE"
                            : "OFFLINE"}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      {selectedDevice && (
        <div className="device-detail">
          <h3>
            端末詳細: {selectedDevice.displayName} (<code>{selectedDevice.deviceId}</code>)
          </h3>
          <p className="muted">
            claimEpoch={selectedDevice.deviceClaimEpoch} · connGen={selectedDevice.connectionGeneration} · revGen=
            {selectedDevice.revocationGeneration} · online={String(selectedDevice.online)} · paused=
            {String(selectedDevice.paused)} · stopped={String(selectedDevice.emergencyStopped)} · revoked=
            {String(selectedDevice.revoked)}
          </p>
          <div className="button-row">
            <button
              type="button"
              disabled={busy || managementDisabled || selectedDevice.paused || selectedDevice.revoked}
              onClick={() => void onControlDevice(selectedDevice.deviceId, "pause")}
            >
              一時停止 (Pause)
            </button>
            <button
              type="button"
              disabled={
                busy ||
                managementDisabled ||
                !selectedDevice.paused ||
                selectedDevice.emergencyStopped ||
                selectedDevice.revoked
              }
              onClick={() => void onControlDevice(selectedDevice.deviceId, "resume")}
            >
              再開 (Resume)
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy}
              onClick={() => void onControlDevice(selectedDevice.deviceId, "emergency-stop")}
            >
              緊急停止 (Emergency Stop)
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy || selectedDevice.revoked}
              onClick={() => void onControlDevice(selectedDevice.deviceId, "revoke")}
            >
              端末失効 (Revoke)
            </button>
          </div>

          <h4>詳細同意 (Capability Consents)</h4>
          <div className="form-row">
            <label>
              Capability
              <select value={capKind} onChange={(e) => setCapKind(e.target.value)}>
                {CAPABILITY_OPTIONS.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </label>
            <label>
              TTL (秒)
              <input
                type="number"
                min={60}
                max={86400}
                value={ttlSeconds}
                onChange={(e) => setTtlSeconds(Number(e.target.value) || 1800)}
              />
            </label>
            <label>
              Target Scope JSON
              <input value={scopeText} onChange={(e) => setScopeText(e.target.value)} />
            </label>
            <button type="button" disabled={busy || managementDisabled} onClick={() => void handleConsentSubmit(true)}>
              許可 (Grant)
            </button>
            <button type="button" disabled={busy || managementDisabled} onClick={() => void handleConsentSubmit(false)}>
              取消 (Revoke)
            </button>
          </div>
          {scopeError && <p className="error-text">{scopeError}</p>}

          <ul className="compact-list">
            {consents.map((c) => (
              <li key={c.capabilityKind}>
                <strong>{c.capabilityKind}</strong>: granted={String(c.granted)} · ver={c.consentVersion} · expires=
                {c.expiresAt ?? "none"} · scope={JSON.stringify(c.targetScope)}{" "}
                <button type="button" disabled={busy || managementDisabled} onClick={() => loadConsentIntoEditor(c)}>
                  読込
                </button>
              </li>
            ))}
          </ul>

          <h4>Dispatch 履歴 ({dispatches.length})</h4>
          <ul className="compact-list">
            {dispatches.map((d) => (
              <li key={d.dispatchId}>
                <code>{d.dispatchId.slice(0, 8)}</code> · <strong>{d.operation}</strong> · status=
                <strong>{d.status}</strong> · win={d.windowIdentity ?? "-"}#{d.windowGeneration ?? "-"} · receipt=
                {d.receiptRef ?? "-"}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
