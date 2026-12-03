"use strict";
const byId = id => document.getElementById(id);
const getInvoke = () => window.__TAURI_INTERNALS__?.invoke ?? window.__TAURI__?.core?.invoke;
const showText = (el, text) => { if (el) el.textContent = String(text); };

let ipcToken = null;

function failClosed(message) {
  showText(byId("connection"), message);
  byId("pair").disabled = true;
  byId("perform").disabled = true;
  byId("pause").disabled = true;
  byId("resume").disabled = true;
  if (byId("disconnect")) byId("disconnect").disabled = true;
  if (byId("unpair")) byId("unpair").disabled = true;
  if (byId("save-conn")) byId("save-conn").disabled = true;
  if (byId("save-policy")) byId("save-policy").disabled = true;
  byId("stop").disabled = true;
  byId("revoke").disabled = true;
}

function update(s) {
  const statusMap = {
    UNPAIRED_OFFLINE: "● 未接続 · 未ペアリング",
    ONLINE_MOCK: s.paused ? "● 接続中 · 一時停止中 (PAUSED)" : "● 接続中 (Mock)",
    REVOKED: "● 無効化済み · 端末停止",
    JOURNAL_UNAVAILABLE: "● Journal利用不可 · 安全停止中",
  };
  showText(byId("connection"), statusMap[s.connection] ?? s.connection);
  const channel = s.buildChannel ? ` · ${s.buildChannel}` : " · DEVELOPMENT_UNSIGNED";
  showText(byId("mode-badge"), `${s.realDeviceIoEnabled ? "REAL_OPT_IN" : "SIMULATOR"}${channel}`);
  showText(byId("endpoint"), s.serverEndpoint ?? "未接続");
  showText(byId("device-id"), s.deviceId ?? "-");
  showText(byId("identity-id"), s.deviceIdentityId ?? "-");
  showText(byId("owner-id"), s.ownerUserId ?? "-");
  showText(byId("tenant-id"), s.tenantId ?? "-");
  showText(byId("grant-expiry"), s.grantExpiresAtMs ? `${s.grantExpiresAtMs} ms` : "なし");
  showText(byId("real-io"), s.realDeviceIoEnabled ? "ON (要認可)" : "OFF");

  const caps = byId("caps");
  caps.replaceChildren();
  for (const name of s.capabilities || []) {
    const li = document.createElement("li");
    li.textContent = name;
    caps.appendChild(li);
  }
  const perms = s.activePermissions || {};
  for (const [k, v] of Object.entries(perms)) {
    if (typeof v === "boolean" && v) {
      const li = document.createElement("li");
      li.textContent = `permission:${k}`;
      caps.appendChild(li);
    }
  }

  showText(byId("pending"), s.pendingAction);

  const winList = byId("windows");
  winList.replaceChildren();
  for (const w of s.targetWindows || []) {
    const li = document.createElement("li");
    li.textContent = `${w.processName} (${w.windowGeneration}) exp=${w.expiresAtMs}`;
    winList.appendChild(li);
  }

  const unknownCount = s.unknownCount ?? 0;
  showText(byId("unknown-banner"), `UNKNOWN: ${unknownCount}件`);

  const jList = byId("journal-history");
  jList.replaceChildren();
  const entries = s.journalHistory || [];
  if (entries.length === 0) {
    const li = document.createElement("li");
    li.textContent = "記録された操作はありません";
    jList.appendChild(li);
  } else {
    for (const entry of entries) {
      const li = document.createElement("li");
      li.textContent = `${entry.intentId}: ${entry.state} `;
      if (entry.requiresReconfirmation) {
        const btn = document.createElement("button");
        btn.className = "secondary";
        btn.textContent = "未適用として確認終了";
        btn.addEventListener("click", () =>
          call("confirm_unknown_intent", { intentId: entry.intentId, confirmedApplied: false })
        );
        li.appendChild(btn);
      }
      jList.appendChild(li);
    }
  }

  const audit = byId("audit");
  audit.replaceChildren();
  for (const entry of s.audit || []) {
    const li = document.createElement("li");
    li.textContent = entry;
    audit.appendChild(li);
  }

  byId("pair").disabled = true;
  byId("perform").disabled = true;
  byId("pause").disabled = s.stopped || s.revoked || s.paused;
  byId("resume").disabled = s.stopped || s.revoked || !s.paused || !s.persisted || unknownCount > 0;
  if (byId("disconnect")) byId("disconnect").disabled = s.revoked || !s.persisted;
  if (byId("unpair")) byId("unpair").disabled = s.revoked || !s.persisted;
  if (byId("save-conn")) byId("save-conn").disabled = s.revoked;
  if (byId("save-policy")) byId("save-policy").disabled = s.stopped || s.revoked;
  byId("stop").disabled = s.stopped || s.revoked;
  byId("revoke").disabled = s.revoked || !s.persisted;
}

async function initSession() {
  const invoke = getInvoke();
  if (!invoke) {
    failClosed("● ブラウザプレビューのみ / Tauri未接続");
    return;
  }
  try {
    const boot = await invoke("init_ui_session");
    ipcToken = boot.ipcToken;
    update(boot.snapshot);
  } catch {
    failClosed("● UIセッション認証エラー · 操作は禁止");
  }
}

async function call(command, extraArgs = {}) {
  const invoke = getInvoke();
  if (!invoke || !ipcToken) {
    failClosed("● ブラウザプレビューのみ / Tauri未認証");
    return;
  }
  try {
    update(await invoke(command, { ipcToken, ...extraArgs }));
  } catch {
    failClosed("● 状態取得または操作エラー · 操作は禁止");
  }
}

byId("pause").addEventListener("click", () => call("pause_local"));
byId("resume").addEventListener("click", () => call("resume_local"));
byId("disconnect")?.addEventListener("click", () => call("disconnect_local"));
byId("unpair")?.addEventListener("click", () => call("unpair_local"));
byId("save-conn")?.addEventListener("click", () =>
  call("configure_connection", {
    endpoint: byId("cfg-endpoint")?.value ?? "",
    caPinSha256: byId("cfg-pin")?.value ?? "",
  })
);
byId("save-policy")?.addEventListener("click", () => {
  const split = v => (v || "").split(",").map(x => x.trim()).filter(Boolean);
  call("configure_local_policy", {
    allowedDesktopApps: split(byId("cfg-apps")?.value),
    allowedBrowserOrigins: split(byId("cfg-origins")?.value),
    allowMockBuild: false,
    allowMockAndroid: false,
  });
});
byId("stop").addEventListener("click", () => call("stop_local"));
byId("revoke").addEventListener("click", () => call("revoke_local"));

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initSession);
} else {
  initSession();
}
