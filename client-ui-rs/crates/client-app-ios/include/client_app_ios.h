#ifndef CLIENT_APP_IOS_H
#define CLIENT_APP_IOS_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * Opaque handle to a Rust-managed iOS Spaces V8 session.
 * Created with aiagent_ios_create_session and destroyed with aiagent_ios_destroy_session.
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
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @param action_json NUL-terminated UTF-8 JSON action payload.
 * @return Heap-allocated NUL-terminated UTF-8 JSON string. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_dispatch_json(AiAgentIosSession *session, const char *action_json);

/**
 * Renders the self-contained, zero-React Rust-authored HTML shell document for aiagent-app://.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 HTML string, or NULL if session is NULL.
 *         Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_render_shell_html(AiAgentIosSession *session);

/**
 * Handles iOS background transition: disconnects SSE & Observe WS, wipes Observe frame/texture
 * buffers immediately, and flags re-authorization required for the next resume.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON lifecycle report. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_on_background(AiAgentIosSession *session);

/**
 * Handles iOS active/resume transition: keeps streams fail-closed and requires re-authorization
 * before SSE or Observe connections may be re-established.
 *
 * @param session Valid session handle from aiagent_ios_create_session.
 * @return Heap-allocated NUL-terminated UTF-8 JSON lifecycle report. Must be freed with aiagent_ios_free_string.
 */
char *aiagent_ios_on_resume(AiAgentIosSession *session);

/**
 * Destroys an iOS session handle and zeroizes all sensitive in-memory state.
 * Safe to call with NULL.
 */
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
