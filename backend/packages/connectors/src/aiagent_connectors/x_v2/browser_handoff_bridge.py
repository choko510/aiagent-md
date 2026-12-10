"""X-P02: PostgreSQL Browser Handoff Bridge connecting XBrowserHandoffService to `agent.browser_sessions`.

Binds `(handoff_id, browser_session_id, tenant_id, owner_id, workspace_id, provider_id, purpose, expires_at)`,
verifies owner/tenant isolation, decrypts AEAD-sealed Playwright `storage_state` using AAD
`browser-storage-v1|{tenant_id}|{owner_id}|{task_id}|{browser_session_id}`, enforces single-use
consumption, and immediately wipes storage & closes the browser session on completion or abort.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from aiagent_core import config
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from aiagent_connectors.x_v2.contracts import (
    XErrorCode,
    XProviderError,
    XProviderId,
    parse_utc_iso,
)

DEFAULT_BRIDGE_HANDOFF_TTL_S = 600.0


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def browser_storage_aad(*, tenant_id: str, owner_id: str, task_id: str, browser_session_id: str) -> bytes:
    """Canonical AAD matching `aiagent_api.app._encrypt_browser_storage_state`."""
    return f"browser-storage-v1|{tenant_id}|{owner_id}|{task_id}|{browser_session_id}".encode()


def _resolve_storage_key(storage_keyring: Any | None, key_id: str | None = None) -> tuple[str, AESGCM]:
    if storage_keyring is not None:
        if hasattr(storage_keyring, "active") and hasattr(storage_keyring, "cipher"):
            kid = key_id or str(storage_keyring.active)
            return kid, storage_keyring.cipher(kid)
        if isinstance(storage_keyring, Mapping):
            if key_id is not None:
                raw_k = storage_keyring.get(key_id)
                if raw_k is None:
                    raise XProviderError(XErrorCode.BLOCKED_POLICY, f"Unknown browser storage key_id {key_id!r}")
                kb = bytes(raw_k) if isinstance(raw_k, (bytes, bytearray)) else bytes.fromhex(str(raw_k).strip())
                return key_id, AESGCM(kb)
            if not storage_keyring:
                raise XProviderError(XErrorCode.BLOCKED_POLICY, "Empty browser storage keyring")
            first_kid, first_val = next(iter(storage_keyring.items()))
            kb = (
                bytes(first_val) if isinstance(first_val, (bytes, bytearray)) else bytes.fromhex(str(first_val).strip())
            )
            return str(first_kid), AESGCM(kb)

    ring_secret = config.secret("AIAGENT_BROWSER_STORAGE_KEYS", required=False)
    if ring_secret is not None:
        doc = json.loads(ring_secret.reveal())
        if isinstance(doc, dict) and isinstance(doc.get("keys"), dict) and doc.get("active"):
            kid = key_id or str(doc["active"])
            raw_hex = doc["keys"].get(kid)
            if raw_hex is None:
                raise XProviderError(XErrorCode.BLOCKED_POLICY, f"Missing browser storage key_id {kid!r}")
            return kid, AESGCM(bytes.fromhex(str(raw_hex).strip()))

    single = config.secret("AIAGENT_BROWSER_STORAGE_KEY", required=False)
    if single is not None:
        kb = bytes.fromhex(single.reveal().strip())
        if len(kb) != 32:
            raise XProviderError(XErrorCode.BLOCKED_POLICY, "Invalid browser storage key length")
        return key_id or "v1", AESGCM(kb)

    raise XProviderError(XErrorCode.BLOCKED_POLICY, "BROWSER_STORAGE_KEY_UNAVAILABLE")


def encrypt_browser_storage_state(
    state_dict: Mapping[str, Any],
    *,
    storage_keyring: Any | None,
    tenant_id: str,
    owner_id: str,
    task_id: str,
    browser_session_id: str,
) -> tuple[bytes, bytes, str, str]:
    """Encrypt Playwright `storage_state` using AES-256-GCM bound to session AAD."""
    key_id, cipher = _resolve_storage_key(storage_keyring)
    plaintext = json.dumps(dict(state_dict), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    aad = browser_storage_aad(
        tenant_id=tenant_id,
        owner_id=owner_id,
        task_id=task_id,
        browser_session_id=browser_session_id,
    )
    nonce = os.urandom(12)
    ciphertext = cipher.encrypt(nonce, plaintext, aad)
    digest = hashlib.sha256(plaintext).hexdigest()
    return nonce, ciphertext, key_id, digest


def decrypt_browser_storage_state(
    *,
    nonce: bytes,
    ciphertext: bytes,
    key_id: str,
    expected_sha256: str,
    storage_keyring: Any | None,
    tenant_id: str,
    owner_id: str,
    task_id: str,
    browser_session_id: str,
) -> dict[str, Any]:
    """Decrypt and integrity-verify Playwright `storage_state` from `agent.browser_sessions`."""
    _, cipher = _resolve_storage_key(storage_keyring, key_id=key_id)
    aad = browser_storage_aad(
        tenant_id=tenant_id,
        owner_id=owner_id,
        task_id=task_id,
        browser_session_id=browser_session_id,
    )
    try:
        plaintext = cipher.decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise XProviderError(
            XErrorCode.TENANT_ISOLATION_VIOLATION,
            "Browser storage_state AEAD verification failed",
        ) from exc
    actual_sha = hashlib.sha256(plaintext).hexdigest()
    if not hmac.compare_digest(actual_sha, expected_sha256):
        raise XProviderError(
            XErrorCode.PARSE_ERROR,
            "Browser storage_state SHA-256 integrity mismatch",
        )
    parsed = json.loads(plaintext.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise XProviderError(XErrorCode.PARSE_ERROR, "Decrypted browser storage_state is not a JSON object")
    return parsed


@dataclass
class HandoffBinding:
    """Single-use binding between an X handoff ticket and a PostgreSQL `agent.browser_sessions` row."""

    handoff_id: str
    browser_session_id: str
    tenant_id: str
    owner_id: str
    workspace_id: str
    provider_id: XProviderId
    purpose: str
    task_id: str
    expires_at: str
    consumed: bool = False


class PostgresBrowserHandoffBridge:
    """Server-side bridge binding X browser handoffs to `agent.browser_sessions` SQL takeover functions."""

    def __init__(
        self,
        *,
        db: Any,
        storage_keyring: Any | None = None,
        handoff_ttl_s: float = DEFAULT_BRIDGE_HANDOFF_TTL_S,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._db = db
        self._storage_keyring = storage_keyring
        self._handoff_ttl_s = handoff_ttl_s
        self._clock = clock
        self._bindings: dict[str, HandoffBinding] = {}

    def _get_verified_binding(
        self,
        handoff_id: str,
        *,
        tenant_id: str,
        owner_id: str,
        browser_session_id: str | None = None,
        workspace_id: str | None = None,
    ) -> HandoffBinding:
        binding = self._bindings.get(handoff_id)
        if binding is None:
            raise XProviderError(
                XErrorCode.LOGIN_REQUIRED,
                f"Browser handoff binding {handoff_id!r} not found",
            )
        if binding.tenant_id != tenant_id or binding.owner_id != owner_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Browser handoff binding belongs to a different tenant or owner",
                provider_id=binding.provider_id,
            )
        if workspace_id is not None and binding.workspace_id != workspace_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Browser handoff binding belongs to a different workspace",
                provider_id=binding.provider_id,
            )
        if browser_session_id is not None and binding.browser_session_id != browser_session_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Browser session ID does not match handoff binding",
                provider_id=binding.provider_id,
            )
        if binding.consumed:
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                f"Browser handoff {handoff_id!r} has already been consumed",
                provider_id=binding.provider_id,
            )
        exp_dt = parse_utc_iso(binding.expires_at)
        if exp_dt is None or self._clock() >= exp_dt:
            binding.consumed = True
            raise XProviderError(
                XErrorCode.AUTH_EXPIRED,
                f"Browser handoff {handoff_id!r} has expired",
                provider_id=binding.provider_id,
            )
        return binding

    def start_takeover_handoff(
        self,
        *,
        handoff_id: str,
        browser_session_id: str,
        tenant_id: str,
        owner_id: str,
        workspace_id: str,
        provider_id: XProviderId,
        purpose: str = "x_research",
        reason: str = "X_BROWSER_HANDOFF",
        expires_at: str | None = None,
    ) -> HandoffBinding:
        """Start human takeover on `agent.browser_sessions` and bind it 1-to-1 to `handoff_id`."""
        with self._db.tx(tenant=tenant_id) as c:
            session_row = c.execute(
                "SELECT id, tenant_id, owner_user_id, task_id, state"
                " FROM agent.browser_sessions"
                " WHERE id=%s AND closed_at IS NULL",
                (browser_session_id,),
            ).fetchone()
            if session_row is None:
                raise XProviderError(
                    XErrorCode.LOGIN_REQUIRED,
                    f"Active browser session {browser_session_id!r} not found",
                    provider_id=provider_id,
                )
            if str(session_row["tenant_id"]) != tenant_id or str(session_row["owner_user_id"]) != owner_id:
                raise XProviderError(
                    XErrorCode.TENANT_ISOLATION_VIOLATION,
                    "Browser session belongs to a different tenant or owner",
                    provider_id=provider_id,
                )
            started = c.execute(
                "SELECT generation, goal_revision, lease_epoch, state, mode"
                " FROM agent.browser_session_takeover_start(%s,%s,%s,%s)",
                (tenant_id, browser_session_id, owner_id, reason[:128]),
            ).fetchone()
            if started is None:
                raise XProviderError(
                    XErrorCode.LOGIN_REQUIRED,
                    f"Browser session {browser_session_id!r} cannot enter human takeover",
                    provider_id=provider_id,
                )
            task_id = str(session_row["task_id"])

        resolved_exp = expires_at or _iso_utc(self._clock() + timedelta(seconds=self._handoff_ttl_s))
        binding = HandoffBinding(
            handoff_id=handoff_id,
            browser_session_id=browser_session_id,
            tenant_id=tenant_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            purpose=purpose,
            task_id=task_id,
            expires_at=resolved_exp,
            consumed=False,
        )
        self._bindings[handoff_id] = binding
        return binding

    def store_takeover_storage_state(
        self,
        *,
        handoff_id: str,
        tenant_id: str,
        owner_id: str,
        storage_state: Mapping[str, Any],
        current_url: str | None = None,
    ) -> None:
        """AEAD-seal `storage_state` and persist via `agent.browser_session_takeover_set_storage`."""
        binding = self._get_verified_binding(handoff_id, tenant_id=tenant_id, owner_id=owner_id)
        nonce, ciphertext, key_id, sha_hex = encrypt_browser_storage_state(
            storage_state,
            storage_keyring=self._storage_keyring,
            tenant_id=binding.tenant_id,
            owner_id=binding.owner_id,
            task_id=binding.task_id,
            browser_session_id=binding.browser_session_id,
        )
        with self._db.tx(tenant=binding.tenant_id) as c:
            row = c.execute(
                "SELECT agent.browser_session_takeover_set_storage(%s,%s,%s,%s,%s,%s,%s,NULL,false,%s) AS ok",
                (
                    binding.tenant_id,
                    binding.browser_session_id,
                    binding.owner_id,
                    nonce,
                    ciphertext,
                    key_id,
                    sha_hex,
                    current_url,
                ),
            ).fetchone()
        if not (row and row.get("ok")):
            raise XProviderError(
                XErrorCode.LOGIN_REQUIRED,
                "Failed to persist encrypted browser takeover storage_state",
                provider_id=binding.provider_id,
            )

    def _fetch_and_complete_sync(
        self,
        handoff_id: str,
        *,
        tenant_id: str,
        owner_id: str,
        browser_session_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        binding = self._get_verified_binding(
            handoff_id,
            tenant_id=tenant_id,
            owner_id=owner_id,
            browser_session_id=browser_session_id,
            workspace_id=workspace_id,
        )
        # Single-use consumption: mark consumed before decryption/completion so replay is impossible.
        binding.consumed = True

        with self._db.tx(tenant=binding.tenant_id) as c:
            row = c.execute(
                "SELECT task_id, storage_state_nonce, storage_state_ciphertext,"
                " storage_state_key_id, storage_state_sha256"
                " FROM agent.browser_sessions"
                " WHERE tenant_id=%s AND owner_user_id=%s AND id=%s AND closed_at IS NULL",
                (binding.tenant_id, binding.owner_id, binding.browser_session_id),
            ).fetchone()
            if row is None or row.get("storage_state_ciphertext") is None:
                c.execute(
                    "SELECT agent.browser_session_takeover_abort(%s,%s,%s) AS ok",
                    (binding.tenant_id, binding.browser_session_id, binding.owner_id),
                )
                raise XProviderError(
                    XErrorCode.LOGIN_REQUIRED,
                    "No encrypted browser storage_state found for handoff session",
                    provider_id=binding.provider_id,
                )

            nonce = bytes(row["storage_state_nonce"])
            ciphertext = bytes(row["storage_state_ciphertext"])
            key_id = str(row["storage_state_key_id"])
            sha_hex = str(row["storage_state_sha256"])
            task_id = str(row["task_id"])

            # Complete takeover transition, then immediately wipe storage & close session so cookies do not linger.
            c.execute(
                "SELECT generation, goal_revision, lease_epoch, state, mode"
                " FROM agent.browser_session_takeover_complete(%s,%s,%s)",
                (binding.tenant_id, binding.browser_session_id, binding.owner_id),
            ).fetchone()
            c.execute(
                "SELECT agent.browser_session_takeover_abort(%s,%s,%s) AS ok",
                (binding.tenant_id, binding.browser_session_id, binding.owner_id),
            ).fetchone()

        return decrypt_browser_storage_state(
            nonce=nonce,
            ciphertext=ciphertext,
            key_id=key_id,
            expected_sha256=sha_hex,
            storage_keyring=self._storage_keyring,
            tenant_id=binding.tenant_id,
            owner_id=binding.owner_id,
            task_id=task_id,
            browser_session_id=binding.browser_session_id,
        )

    async def storage_state_fetcher(
        self,
        handoff_id: str,
        tenant_id: str,
        owner_id: str,
        browser_session_id: str | None = None,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Async fetcher compatible with `XBrowserHandoffService` and `XAccountLifecycleManager`."""
        return await asyncio.to_thread(
            self._fetch_and_complete_sync,
            handoff_id,
            tenant_id=tenant_id,
            owner_id=owner_id,
            browser_session_id=browser_session_id,
            workspace_id=workspace_id,
        )

    def abort_handoff(
        self,
        *,
        handoff_id: str,
        tenant_id: str,
        owner_id: str,
    ) -> bool:
        """Abort a pending handoff, immediately wiping storage and closing the browser session."""
        binding = self._bindings.get(handoff_id)
        if binding is None:
            return False
        if binding.tenant_id != tenant_id or binding.owner_id != owner_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Cannot abort browser handoff belonging to another tenant or owner",
                provider_id=binding.provider_id,
            )
        binding.consumed = True
        with self._db.tx(tenant=binding.tenant_id) as c:
            row = c.execute(
                "SELECT agent.browser_session_takeover_abort(%s,%s,%s) AS ok",
                (binding.tenant_id, binding.browser_session_id, binding.owner_id),
            ).fetchone()
        return bool(row and row.get("ok"))
