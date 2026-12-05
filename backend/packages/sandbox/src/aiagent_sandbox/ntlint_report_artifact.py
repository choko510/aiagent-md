"""Serialize a bounded report with its existing signed command receipt.

This does not execute ntlint or authorize Provider egress. Only a trusted Cell
consumer may call it after the Supervisor has stopped the process tree.
"""

from __future__ import annotations

from aiagent_domain import canonical_json


def pack_ntlint_report_artifact(receipt: bytes, proof: bytes, stdout: str) -> bytes:
    if (
        not isinstance(receipt, bytes)
        or not 1 <= len(receipt) <= 16384
        or not isinstance(proof, bytes)
        or len(proof) != 64
        or not isinstance(stdout, str)
    ):
        raise ValueError("invalid ntlint report Artifact")
    try:
        if len(stdout.encode("utf-8")) > 1_048_576:
            raise ValueError("invalid ntlint report Artifact")
        result = canonical_json(
            {"version": 1, "receipt": receipt.decode("utf-8"), "proof": proof.decode("ascii"), "stdout": stdout}
        ).encode("utf-8")
        if len(result) > 2_000_000:
            raise ValueError("invalid ntlint report Artifact")
        return result
    except UnicodeError as exc:
        raise ValueError("invalid ntlint report Artifact") from exc
