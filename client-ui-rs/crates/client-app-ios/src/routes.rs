//! Canonical Backend API routes and transport identity envelopes for `client-app-ios`.
//!
//! Single source of truth: re-exports `client_transport::routes` unconditionally on both
//! host targets and `aarch64-apple-ios`.

pub use client_transport::routes::*;
