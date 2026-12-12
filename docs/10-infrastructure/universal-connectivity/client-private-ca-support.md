# Client Private CA Support Scope

This document defines the exact, fail-closed private Certificate Authority (CA) trust model across all supported `aiagent-md` client platforms for Universal Connectivity.

## Core Security Invariants

1. **Fail-Closed Verification**: TLS certificate chain and hostname verification are always enabled on every platform. Clients **MUST NEVER** disable certificate verification, disable hostname verification, or expose `danger_accept_invalid_certs` / `danger_accept_invalid_hostnames` (or platform equivalents).
2. **HTTPS-Only Remote Origins**: Non-loopback plaintext `http://` and `ws://` origins are rejected unconditionally. Loopback `http://` (`127.0.0.1`, `localhost`, `[::1]`) is restricted to debug/test builds (`allow-loopback-http` triggers `compile_error!` in release builds).
3. **Explicit Private CA Trust**: Private/internal CAs (for example, corporate PKI, Step-CA, Vault PKI, or self-hosted Tailscale/LAN roots) are trusted **only** via the OS trust store or an explicitly configured `TlsTrustPolicy::ExplicitCaPem` PEM bundle.
4. **Accurate TLS Diagnostics**: Connectivity probes (`ProductClient::probe_connectivity` / `ProductClient::probe_connectivity_detailed`) report `tls_ok: true` / `TlsProbeStatus::Verified` **only** after a real HTTPS TLS handshake succeeds. Pre-TLS failures (DNS resolution, TCP connect refused, timeout) and plaintext loopback connections report `tls_ok: false` and `TlsProbeStatus::NotTested`; TLS handshake/verification errors report `tls_ok: false` and `TlsProbeStatus::Failed`.

## Platform Support Matrix

| Platform | Crate / Runtime | Default Trust Store | Explicit Private CA Support | Notes & Operational Guidance |
|---|---|---|---|---|
| **Web (Browser / WASM)** | `client-app-web` (`web_sys::Window::fetch_with_request`, `web_sys::WebSocket`) | Browser & OS root trust store | **OS / Browser trust store only** (browsers do not allow JS/WASM to inject custom CA roots at runtime) | Install the enterprise/private root CA into the OS or browser certificate store (e.g., Windows Trusted Root Certification Authorities, macOS System Keychain, Chrome/Firefox enterprise policy). |
| **Windows Desktop** | `client-app-desktop` (`client-transport` `reqwest` + `rustls-tls-native-roots`) | Windows OS root store (`rustls-tls-native-roots`) + bundled WebPKI roots | **Supported**: `TlsTrustPolicy::ExplicitCaPem { pem_bytes }` multi-certificate PEM bundle (root + intermediate CAs) | `ProductClient` loads all X.509 certificates from `pem_bytes` via `reqwest::Certificate::from_pem_bundle`. Empty, non-UTF-8, or malformed bundles fail closed at client construction time. |
| **Android** | `client-app-android` (`client-transport` + Android runtime) | Android `TrustManager` / Network Security Config + `rustls-tls-native-roots` | **Supported**: Android Network Security Config (`<trust-anchors>` user/enterprise CAs where configured) **and** `TlsTrustPolicy::ExplicitCaPem { pem_bytes }` multi-certificate PEM bundle | For enterprise/self-hosted servers without installing a device-wide user CA, configure `explicit_ca_pem_path` on the `ServerProfile` to load the root + intermediate PEM bundle into `ProductClient`. |
| **iOS** | `client-app-ios` (Swift `URLSession` + Apple ATS) | Apple ATS & iOS OS trust store | **OS trust store only** (`URLSession` / iOS Configuration Profile / MDM) | Install the private root CA via an Apple Configuration Profile (`.mobileconfig`) or MDM and enable full trust in *Settings -> General -> About -> Certificate Trust Settings*. `native-http` / `reqwest` is disabled on iOS; ATS exceptions are not used to bypass TLS verification. |

## `ExplicitCaPem` Multi-Certificate Bundle Requirements

When `TlsTrustPolicy::ExplicitCaPem { pem_bytes }` is configured on native Rust clients (Windows Desktop and Android):

- **Format**: UTF-8 PEM containing one or more concatenated X.509 certificates (`-----BEGIN CERTIFICATE-----` ... `-----END CERTIFICATE-----`), supporting both single root CAs and multi-certificate bundles (root + intermediate CA chain).
- **Validation (Fail-Closed)**:
  - Empty or whitespace-only payloads are rejected with `TransportError::TlsError`.
  - Non-UTF-8 payloads are rejected with `TransportError::TlsError`.
  - Missing or unbalanced `BEGIN CERTIFICATE` / `END CERTIFICATE` markers are rejected with `TransportError::TlsError`.
  - Every certificate block in the bundle must parse cleanly via `reqwest::Certificate::from_pem_bundle`; if any block is malformed or skipped, client construction fails closed with `TransportError::TlsError`.
- **Scope**: Added root certificates apply only to the `ProductClient` instance (both REST `http` and long-lived `sse_http` clients) for that `ServerProfile` and never mutate global OS trust stores.
