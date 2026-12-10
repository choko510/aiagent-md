#ifndef CLIENT_APP_IOS_H
#define CLIENT_APP_IOS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * Opaque handle to a Rust-managed iOS Spaces V8 session.
 * Created with aiagent_ios_create_session and destroyed with aiagent_ios_destroy_session.
 *
 * ABA-safe, thread-safe, and lifetime-safe: handles are backed by a strictly monotonic,
 * never-reused 64-bit registry key rather than recycled heap addresses. Concurrent calls
 * and delayed callbacks after destruction fail closed without dereferencing freed memory.
 */
typedef struct AiAgentIosSession AiAgentIosSession;

/**
 * Creates a new iOS session bound to an HTTPS-only backend origin.
 *
 * @param base_url NUL-terminated UTF-8 HTTPS URL (e.g. "https://api.example.com").
 *                 Plaintext http://, ws://, file://, and malformed URLs return NULL.
 * @return Opaque session handle, or NULL on validation failure.
 */
AiAgentIosSession *aiagent_ios_create_session(const char *base_url);

/**
 * Dispatches a JSON-encoded IosAction into the Rust session and returns a JSON response.
 * Inputs larger than 4 MiB or invalid UTF-8 are rejected cleanly.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param action_json NUL-terminated UTF-8 JSON action payload.
 * @return Heap-allocated NUL-terminated UTF-8 JSON string. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_dispatch_json(AiAgentIosSession *session, const char *action_json);

/**
 * Verifies Keychain-stored credentials against the real backend GET /v1/auth/session endpoint.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param bearer_token NUL-terminated UTF-8 bearer token (or NULL).
 * @param csrf_token NUL-terminated UTF-8 CSRF token (or NULL).
 * @return Heap-allocated NUL-terminated UTF-8 JSON string. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_verify_session(
    AiAgentIosSession *session,
    const char *bearer_token,
    const char *csrf_token
);

/**
 * Polls pending asynchronous backend events without blocking.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON poll response. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_poll_events_json(AiAgentIosSession *session);

/**
 * Acknowledges completed host-side security/resource-cleanup effects (secret store purge,
 * KV prefix/full purge, object URL revocation) so only confirmed effects are dequeued.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param ack_json NUL-terminated UTF-8 JSON IosSecurityEffectsAck.
 * @return Heap-allocated NUL-terminated UTF-8 JSON response. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_ack_security_effects_json(AiAgentIosSession *session, const char *ack_json);


/**
 * Polls pending HTTP and Durable SSE transport requests queued by Rust for execution
 * by the Swift URLSession transport adapter (IosTransportAdapter.swift).
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON payload containing request array,
 *         TransportIdentityEnvelope, and generation/epoch cancellation fences.
 *         Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_poll_transport_requests_json(AiAgentIosSession *session);

/**
 * Submits a raw HTTP response executed by Swift URLSession back into the Rust state machine.
 * Stale session/transport/origin/generation/epoch responses are discarded cleanly in Rust.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param response_json NUL-terminated UTF-8 JSON IosTransportResponse payload.
 * @return Heap-allocated NUL-terminated UTF-8 JSON submit result. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_submit_transport_response_json(
    AiAgentIosSession *session,
    const char *response_json
);

/**
 * Submits a raw SSE chunk, handshake HTTP status, or disconnect event from Swift
 * URLSessionDataDelegate into the Rust Durable SSE state machine.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param event_json NUL-terminated UTF-8 JSON IosSseChunk payload.
 * @return Heap-allocated NUL-terminated UTF-8 JSON submit result. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_submit_sse_event_json(
    AiAgentIosSession *session,
    const char *event_json
);

/**
 * Renders the self-contained, zero-React Rust-authored HTML shell document for aiagent-app://.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 HTML string, or NULL if session is NULL or destroyed.
 *         Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_render_shell_html(AiAgentIosSession *session);

/**
 * Renders the static local-scheme stylesheet for aiagent-app://shell/app.css (hardened CSP).
 * Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_render_shell_css(AiAgentIosSession *session);

/**
 * Renders the static local-scheme script for aiagent-app://shell/app.js (hardened CSP).
 * Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_render_shell_js(void);

/**
 * Computes and returns a minimal incremental MobileDomPatch JSON payload for
 * window.aiagentApplyDomPatch(...) in iOS WKWebView without full WebView reload.
 * Never patches #v8-composer or #v8-input, preserving IME composition, focus, caret, and selection.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON MobileDomPatch string.
 *         Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_poll_dom_patch_json(AiAgentIosSession *session);

/**
 * Resets the incremental DOM patch tracker (e.g., before a full WebView skeleton remount).
 * Safe to call with NULL or a destroyed handle.
 */
void aiagent_ios_reset_dom_patch_tracker(AiAgentIosSession *session);

/**
 * Captures an immutable AttachmentOperationSnapshot JSON bound to the live session,
 * transport instance, auth/revocation epochs, origin, principal, workspace scope, and draft.
 * Fails closed if the session is NULL, destroyed, or not server-verified.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON payload. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_capture_attachment_snapshot_json(AiAgentIosSession *session);

/**
 * Handles iOS background transition: cancels all in-flight HTTP/SSE requests, disconnects Observe WS,
 * wipes Observe frame/texture buffers immediately, and flags re-authorization required for resume.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON lifecycle report. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_on_background(AiAgentIosSession *session);

/**
 * Handles iOS active/resume transition: keeps streams fail-closed and requires real server
 * GET /v1/auth/session verification before SSE or Observe connections may be re-established.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON lifecycle report. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_on_resume(AiAgentIosSession *session);

/**
 * Destroys an iOS session handle, cancels all in-flight HTTP/SSE streams, and zeroizes all
 * sensitive in-memory state. Safe to call with NULL or repeatedly (idempotent).
 * Destroyed handles are never reused.
 */
/**
 * Applies a Customization Platform 2.0 JSON payload (Theme v2 patch, active Tier 1 extensions,
 * Studio 2.0 sheet state, or Safe Mode flags) to the live iOS session.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param payload_json NUL-terminated UTF-8 JSON payload.
 * @return Heap-allocated NUL-terminated UTF-8 JSON response. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_apply_customization_v2_json(
    AiAgentIosSession *session,
    const char *payload_json
);

/**
 * Renders the current iOS Customization Platform 2.0 adaptive HTML fragment (16 slots,
 * active Tier 1 extensions, Studio 2.0 sheet, Extension Manager, and Safe Mode bar).
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 HTML string. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_render_extensions_html(AiAgentIosSession *session);

/**
 * Immediately activates Safe Mode on the live iOS session, independent of the Extension Host.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param reason Optional NUL-terminated UTF-8 reason string (or NULL).
 * @return Heap-allocated NUL-terminated UTF-8 JSON response. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_enter_safe_mode(AiAgentIosSession *session, const char *reason);

/**
 * Records coarse per-extension render telemetry into ExtensionWatchdog.
 * Background, low-power, and OS-stall frames are excluded from blaming extensions.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param extension_id NUL-terminated UTF-8 extension identifier.
 * @param render_ms Render duration in milliseconds.
 * @param is_background True if the app is backgrounded.
 * @param is_low_power True if the device is in Low Power Mode.
 * @param is_os_stall True if an OS-level stall was detected.
 * @param now_ms Monotonic timestamp in milliseconds.
 * @return Heap-allocated NUL-terminated UTF-8 JSON response. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_record_render_telemetry(
    AiAgentIosSession *session,
    const char *extension_id,
    float render_ms,
    bool is_background,
    bool is_low_power,
    bool is_os_stall,
    uint64_t now_ms
);

/**
 * Records per-extension phase-accurate render telemetry (ir_or_html_ms, dom_apply_ms, frame_ms)
 * into ExtensionWatchdog without equal-split cross-blame (R12-05).
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param extension_id NUL-terminated UTF-8 extension identifier.
 * @param ir_or_html_ms Extension IR/HTML build phase duration in milliseconds.
 * @param dom_apply_ms Extension DOM apply phase duration in milliseconds.
 * @param frame_ms Overall frame duration in milliseconds.
 * @param is_background True if the app is backgrounded.
 * @param is_low_power True if the device is in Low Power Mode.
 * @param is_os_stall True if an OS-level stall was detected.
 * @param now_ms Monotonic timestamp in milliseconds.
 * @return Heap-allocated NUL-terminated UTF-8 JSON response. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_record_render_phase_telemetry(
    AiAgentIosSession *session,
    const char *extension_id,
    float ir_or_html_ms,
    float dom_apply_ms,
    float frame_ms,
    bool is_background,
    bool is_low_power,
    bool is_os_stall,
    uint64_t now_ms
);

void aiagent_ios_destroy_session(AiAgentIosSession *session);

/**
 * Frees a NUL-terminated UTF-8 string returned by any aiagent_ios_* function.
 * Safe to call with NULL.
 */
void aiagent_ios_free_string(char *ptr);

#ifdef __cplusplus
}
#endif

#endif /* CLIENT_APP_IOS_H */
