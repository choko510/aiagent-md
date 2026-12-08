// Minimal bootstrap glue for client-app-web (strictly <= 120 lines, zero business logic).
// Loads ONLY the pre-built static trusted application WASM package (CUI-T18 compliant).

const TRUSTED_WASM_MODULE_PATH = "./pkg/client_app_web.js";
const CLASSIC_FALLBACK_PATH = "/";

function detectMissingCapabilities() {
  const missing = [];
  if (typeof WebAssembly !== "object" || typeof WebAssembly.instantiateStreaming !== "function") {
    if (typeof WebAssembly !== "object") {
      missing.push("WebAssembly");
    }
  }
  if (typeof ReadableStream !== "function") {
    missing.push("ReadableStream");
  }
  if (typeof fetch !== "function") {
    missing.push("Fetch API");
  }
  return missing;
}

function showClassicFallback(reasonText) {
  const root = document.getElementById("rust-v8-root");
  if (root) {
    root.hidden = true;
  }
  const banner = document.getElementById("classic-fallback");
  const reason = document.getElementById("classic-fallback-reason");
  if (reason) {
    reason.textContent = reasonText;
  }
  if (banner) {
    banner.hidden = false;
  }
}

async function boot() {
  const missing = detectMissingCapabilities();
  if (missing.length > 0) {
    showClassicFallback(
      `必須機能 (${missing.join(", ")}) が未対応のため、クラシック版 (${CLASSIC_FALLBACK_PATH}) をご利用ください。`,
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
    showClassicFallback(
      `Rust/WASM アプリの起動に失敗しました (${msg})。クラシック版 (${CLASSIC_FALLBACK_PATH}) へ切り替えてください。`,
    );
  }
}

boot();
