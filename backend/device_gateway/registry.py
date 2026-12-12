"""Pure-stdlib async device channel registry shared by DeviceGatewayServer and RPC relay tests.

Kept free of PyNaCl/WSS imports so `backend/tests/` can exercise real inter-process RPC relay
dispatch, disconnect, and receipt reconciliation without requiring the standalone `PyNaCl`
dependency locked in `backend/device_gateway/requirements-test.lock`.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import OrderedDict
from typing import Any


class DeviceDispatchError(Exception):
    """Pre-dispatch rejection (no effect sent to device)."""


class DeviceOutcomeUnknown(Exception):
    """Post-send timeout, disconnect, or malformed receipt."""


class GatewayDeviceRegistry:
    """Bounded async registry mapping `(tenant_id, owner_user_id, device_id)` to active WSS channels."""

    def __init__(self, *, max_receipts: int = 2048) -> None:
        self._channels: dict[tuple[str, str, str], Any] = {}
        self._capabilities: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._last_control: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._receipts: OrderedDict[tuple[str, str, str, str], dict[str, Any]] = OrderedDict()
        self._max_receipts = max(64, int(max_receipts))
        self._lock = asyncio.Lock()

    async def register(self, tenant_id: str, owner_user_id: str, device_id: str, sender: Any) -> None:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            previous = self._channels.get(key)
            self._channels[key] = sender
            self._capabilities.pop(key, None)
        if previous is not None and previous is not sender:
            close_fn = getattr(previous, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn("SUPERSEDED_BY_NEW_CONNECTION")
            else:
                abort_fn = getattr(previous, "abort_pending", None)
                if callable(abort_fn):
                    abort_fn(ConnectionError("SUPERSEDED_BY_NEW_CONNECTION"))

    async def unregister(self, tenant_id: str, owner_user_id: str, device_id: str, sender: Any | None = None) -> None:
        async with self._lock:
            key = (tenant_id, owner_user_id, device_id)
            if sender is None or self._channels.get(key) is sender:
                self._channels.pop(key, None)
                self._capabilities.pop(key, None)

    async def update_capabilities(
        self,
        tenant_id: str,
        owner_user_id: str,
        device_id: str,
        *,
        revision: int,
        capabilities: list[str],
        sender: Any | None = None,
    ) -> bool:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            active = self._channels.get(key)
            if active is None or (sender is not None and active is not sender):
                return False
            existing = self._capabilities.get(key)
            if existing is not None and int(existing["revision"]) > revision:
                return True
            self._capabilities[key] = {
                "revision": int(revision),
                "capabilities": list(capabilities),
            }
            return True

    async def get_capabilities(self, tenant_id: str, owner_user_id: str, device_id: str) -> dict[str, Any]:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            online = key in self._channels
            caps = self._capabilities.get(key) if online else None
            return {
                "online": online,
                "revision": int(caps["revision"]) if caps is not None else 0,
                "capabilities": list(caps["capabilities"]) if caps is not None else [],
                "lastControl": self._last_control.get(key),
            }

    async def handle_device_control(
        self,
        tenant_id: str,
        owner_user_id: str,
        device_id: str,
        *,
        action: str,
        sender: Any | None = None,
    ) -> bool:
        key = (tenant_id, owner_user_id, device_id)
        async with self._lock:
            if sender is not None and self._channels.get(key) is not sender:
                return False
            self._last_control[key] = action
            self._last_control.move_to_end(key)
            while len(self._last_control) > self._max_receipts:
                self._last_control.popitem(last=False)
            if action in ("STOP", "REVOKE", "DISCONNECT", "PAUSE"):
                self._capabilities.pop(key, None)
            return True

    async def send_control(self, tenant_id: str, owner_user_id: str, device_id: str, action: str) -> bool:
        chan = await self.get(tenant_id, owner_user_id, device_id)
        if chan is None:
            return False
        delivered = False
        send_ctrl = getattr(chan, "send_control", None)
        if callable(send_ctrl):
            try:
                res = await send_ctrl(action)
                delivered = True if res is None else bool(res)
            except Exception:
                delivered = False
        elif action in ("STOP", "REVOKE"):
            close_fn = getattr(chan, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn(f"DEVICE_{action}")
                    delivered = True
        if not delivered:
            await self.unregister(tenant_id, owner_user_id, device_id, chan)
            return False
        await self.handle_device_control(tenant_id, owner_user_id, device_id, action=action, sender=chan)
        if action in ("STOP", "REVOKE"):
            await self.unregister(tenant_id, owner_user_id, device_id, chan)
        return True

    async def get(self, tenant_id: str, owner_user_id: str, device_id: str) -> Any | None:
        async with self._lock:
            return self._channels.get((tenant_id, owner_user_id, device_id))

    async def record_receipt(
        self,
        tenant_id: str,
        tool_intent_id: str,
        receipt: dict[str, Any],
        *,
        owner_user_id: str | None = None,
        device_id: str | None = None,
    ) -> None:
        eff_owner = str(owner_user_id or receipt.get("ownerUserId") or "")
        eff_device = str(device_id or receipt.get("deviceId") or "")
        if not eff_owner or not eff_device:
            return
        key = (tenant_id, eff_owner, eff_device, tool_intent_id)
        async with self._lock:
            self._receipts[key] = dict(receipt)
            self._receipts.move_to_end(key)
            while len(self._receipts) > self._max_receipts:
                self._receipts.popitem(last=False)

    async def lookup_receipt(
        self, tenant_id: str, owner_user_id: str, device_id: str, tool_intent_id: str
    ) -> dict[str, Any] | None:
        async with self._lock:
            key = (tenant_id, owner_user_id, device_id, tool_intent_id)
            cached = self._receipts.get(key)
            if cached is not None:
                self._receipts.move_to_end(key)
                return dict(cached)
            chan = self._channels.get((tenant_id, owner_user_id, device_id))
        if chan is None:
            return None
        try:
            res: dict[str, Any] | None = await chan.query_receipt(tool_intent_id)
            return res
        except Exception:
            return None

    async def dispatch_to_device(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        device_id: str,
        envelope: dict[str, Any],
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        chan = await self.get(tenant_id, owner_user_id, device_id)
        if chan is None:
            raise DeviceDispatchError("DEVICE_OFFLINE")
        try:
            res = await asyncio.wait_for(chan.send_dispatch(envelope), timeout=timeout_s)
        except DeviceDispatchError:
            raise
        except TimeoutError as exc:
            raise DeviceOutcomeUnknown("DEVICE_DISPATCH_TIMEOUT") from exc
        except Exception as exc:
            raise DeviceOutcomeUnknown(f"DEVICE_DISPATCH_LOST: {type(exc).__name__}") from exc
        if not isinstance(res, dict):
            raise DeviceOutcomeUnknown("INVALID_DEVICE_RECEIPT")
        status = res.get("status")
        if status == "REJECTED_PRE_SEND":
            raise DeviceDispatchError(str(res.get("error") or "DEVICE_REJECTED_PRE_SEND"))
        if status != "COMPLETED":
            raise DeviceOutcomeUnknown(str(res.get("error") or "DEVICE_OUTCOME_UNKNOWN"))
        receipt = res.get("receipt")
        if not isinstance(receipt, str) or not receipt.strip() or len(receipt) > 120:
            raise DeviceOutcomeUnknown("MISSING_VALID_DEVICE_RECEIPT")
        intent_id = str(envelope.get("toolIntentId") or "")
        expected_dispatch_id = str(envelope.get("dispatchId") or "")
        if res.get("toolIntentId") is not None and str(res.get("toolIntentId")) != intent_id:
            raise DeviceOutcomeUnknown("DEVICE_RECEIPT_MISMATCH")
        if (
            res.get("dispatchId") is not None
            and expected_dispatch_id
            and str(res.get("dispatchId")) != expected_dispatch_id
        ):
            raise DeviceOutcomeUnknown("DEVICE_RECEIPT_MISMATCH")
        if intent_id:
            entry: dict[str, Any] = {
                "sent": True,
                "status": "COMPLETED",
                "receipt": receipt,
                "ownerUserId": owner_user_id,
                "deviceId": device_id,
                "toolIntentId": intent_id,
                "dispatchId": expected_dispatch_id or str(res.get("dispatchId") or ""),
            }
            for k_opt in ("receiptPayload", "receiptSignatureHex"):
                if isinstance(res.get(k_opt), str):
                    entry[k_opt] = res[k_opt]
            await self.record_receipt(
                tenant_id,
                intent_id,
                entry,
                owner_user_id=owner_user_id,
                device_id=device_id,
            )
        return res

    async def active_count(self) -> int:
        async with self._lock:
            return len(self._channels)

    async def close_all(self) -> None:
        async with self._lock:
            channels = list(self._channels.values())
            self._channels.clear()
            self._capabilities.clear()
        for chan in channels:
            close_fn = getattr(chan, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn("DEVICE_GATEWAY_SHUTDOWN")
