// Minimal bootstrap glue for client-app-web (strictly <= 120 lines, zero business logic).
// Loads ONLY the pre-built static trusted application WASM package (CUI-T18 compliant).
// Zero React fallback: failures route to the static React-free Recovery panel (/recovery).

const TRUSTED_WASM_MODULE_PATH = "./pkg/client_app_web.js";
const RECOVERY_PATH = "/recovery";

function detectMissingCapabilities() {
  const missing = [];
  if (typeof WebAssembly !== "object") {
    missing.push("WebAssembly");
  }
  if (typeof ReadableStream !== "function") {
    missing.push("ReadableStream");
  }
  if (typeof fetch !== "function") {
    missing.push("Fetch API");
  }
  return missing;
}

function wireRecoveryResetButton() {
  const btn = document.getElementById("btn-recovery-reset");
  if (!btn || btn.dataset.wired === "1") {
    return;
  }
  btn.dataset.wired = "1";
  btn.addEventListener("click", () => {
    try {
      const toRemove = [];
      for (let i = 0; i < window.localStorage.length; i += 1) {
        const key = window.localStorage.key(i);
        if (key && key.startsWith("aiagent.v8.")) {
          toRemove.push(key);
        }
      }
      for (const key of toRemove) {
        window.localStorage.removeItem(key);
      }
    } catch (_err) {
      // Ignore storage errors in restricted contexts.
    }
    window.location.assign("/?safe_mode=1");
  });
}

function showRecoveryPanel(reasonText) {
  const root = document.getElementById("rust-v8-root");
  if (root) {
    root.hidden = true;
  }
  const panel = document.getElementById("rust-v8-recovery");
  const reason = document.getElementById("rust-v8-recovery-reason");
  if (reason) {
    reason.textContent = reasonText;
  }
  if (panel) {
    panel.hidden = false;
  }
  wireRecoveryResetButton();
}

async function boot() {
  const missing = detectMissingCapabilities();
  if (missing.length > 0) {
    showRecoveryPanel(
      `必須機能 (${missing.join(", ")}) が未対応です。静的リカバリページ (${RECOVERY_PATH}) または対応ブラウザをご利用ください。`,
    );
    return;
  }

  try {
    const mod = await import(TRUSTED_WASM_MODULE_PATH);
    let wasmExports = null;
    if (typeof mod.default === "function") {
      wasmExports = await mod.default();
    }
    window.__RUST_V8_DIAG__ = Object.freeze({
      wasmMemoryBytes: () =>
        wasmExports && wasmExports.memory && wasmExports.memory.buffer
          ? wasmExports.memory.buffer.byteLength
          : 0,
      statusJson: () => (typeof mod.web_app_status_json === "function" ? mod.web_app_status_json() : "{}"),
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    showRecoveryPanel(
      `Rust/WASM アプリの起動に失敗しました (${msg})。Safe-Start または ${RECOVERY_PATH} をご利用ください。`,
    );
  }
}

boot();
