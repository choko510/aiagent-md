#!/usr/bin/env python3
"""Authoritative validator for CAMP-K Phase K1/K2 & R15 closure artifacts."""

from __future__ import annotations

import json
import sys
from pathlib import Path

EXPECTED_FINDINGS: tuple[str, ...] = (
    "SPEC-GAP-0007",
    "SPEC-GAP-0103",
    "SPEC-GAP-0104",
    "SPEC-GAP-0105",
    "SPEC-GAP-0106",
    "SPEC-GAP-0107",
    "SPEC-GAP-0108",
    "SPEC-GAP-0109",
    "SPEC-GAP-0110",
    "SPEC-GAP-0111",
    "SPEC-GAP-0112",
    "SPEC-GAP-0115",
)

MIN_ARTIFACT_FILES = 25


def main() -> int:
    docs_dir = Path(__file__).resolve().parent
    errors: list[str] = []

    # 1. File count check (>= 25 artifacts)
    all_files = sorted(p for p in docs_dir.iterdir() if p.is_file())
    if len(all_files) < MIN_ARTIFACT_FILES:
        errors.append(f"Expected >= {MIN_ARTIFACT_FILES} files in {docs_dir}, found {len(all_files)}")

    # 2. All JSON files parse cleanly
    json_files = sorted(docs_dir.glob("*.json"))
    parsed_json: dict[str, object] = {}
    for jf in json_files:
        try:
            parsed_json[jf.name] = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"JSON parse failed for {jf.name}: {exc}")

    # 3. All 12 findings present in finding-rebaseline.json and spec-audit-delta-ledger.json
    expected_set = set(EXPECTED_FINDINGS)
    for fname in ("finding-rebaseline.json", "spec-audit-delta-ledger.json"):
        doc = parsed_json.get(fname)
        if not isinstance(doc, dict):
            errors.append(f"Missing or invalid {fname}")
            continue
        found_ids = {f["finding_id"] for f in doc.get("findings", []) if isinstance(f, dict) and "finding_id" in f}
        if found_ids != expected_set:
            missing = sorted(expected_set - found_ids)
            extra = sorted(found_ids - expected_set)
            errors.append(f"{fname} findings mismatch: missing={missing}, extra={extra}")
        if doc.get("total_findings") != len(EXPECTED_FINDINGS):
            errors.append(f"{fname} total_findings={doc.get('total_findings')} != {len(EXPECTED_FINDINGS)}")

    # 4. Reconcile 387 + 604 == 991 between unconfirmed-requirement-inventory.json and closure
    inv = parsed_json.get("unconfirmed-requirement-inventory.json")
    clo = parsed_json.get("unconfirmed-requirement-closure.json")
    if isinstance(inv, dict) and isinstance(clo, dict):
        inv_k_ids = {r["requirement_id"] for r in inv.get("camp_k_requirements", [])}
        inv_oos_ids = {r["requirement_id"] for r in inv.get("out_of_scope_requirements", [])}
        clo_k_ids = {r["requirement_id"] for r in clo.get("camp_k_requirements", [])}
        clo_oos_ids = {r["requirement_id"] for r in clo.get("out_of_scope_requirements", [])}

        if len(inv_k_ids) != 387 or len(clo_k_ids) != 387 or inv_k_ids != clo_k_ids:
            errors.append(
                f"CAMP-K UNCONFIRMED mismatch: inv={len(inv_k_ids)}, closure={len(clo_k_ids)}, equal={inv_k_ids == clo_k_ids}"
            )
        if len(inv_oos_ids) != 604 or len(clo_oos_ids) != 604 or inv_oos_ids != clo_oos_ids:
            errors.append(
                f"Out-of-scope UNCONFIRMED mismatch: inv={len(inv_oos_ids)}, closure={len(clo_oos_ids)}, equal={inv_oos_ids == clo_oos_ids}"
            )
        totals = clo.get("reconciliation_totals", {})
        if (
            totals.get("camp_k_unconfirmed_count") != 387
            or totals.get("out_of_scope_unconfirmed_count") != 604
            or totals.get("reconciled_total") != 991
            or totals.get("unaccounted_count") != 0
        ):
            errors.append(f"unconfirmed-requirement-closure.json reconciliation_totals invalid: {totals}")
        if inv.get("out_of_scope_counts_by_handoff_campaign") != clo.get("out_of_scope_counts_by_handoff_campaign"):
            errors.append("out_of_scope_counts_by_handoff_campaign mismatch between inventory and closure")
    else:
        errors.append("Missing unconfirmed-requirement-inventory.json or unconfirmed-requirement-closure.json")

    # 5. capability-gate-matrix.json matches live capability_matrix(profile="production")
    try:
        from aiagent_core.capability_gate import capability_matrix

        live_matrix = capability_matrix(profile="production")
        saved_matrix = parsed_json.get("capability-gate-matrix.json")
        if saved_matrix != live_matrix:
            errors.append("capability-gate-matrix.json does not match live capability_matrix(profile='production')")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"Failed live capability_matrix verification: {exc}")

    # 6. privacy-data-inventory.json matches live aiagent_core.privacy.get_privacy_inventory()
    try:
        from aiagent_core.privacy import get_privacy_inventory

        live_inv = get_privacy_inventory()
        saved_inv = parsed_json.get("privacy-data-inventory.json")
        if not isinstance(saved_inv, dict) or saved_inv.get("stores") != live_inv:
            errors.append("privacy-data-inventory.json stores do not match live get_privacy_inventory()")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"Failed live privacy inventory verification: {exc}")

    if errors:
        print("CAMP-K ARTIFACT VALIDATION FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        "CAMP-K ARTIFACT VALIDATION PASSED:\n"
        f"  - artifact_files: {len(all_files)} (>= {MIN_ARTIFACT_FILES})\n"
        f"  - json_files_validated: {len(json_files)}\n"
        f"  - findings_verified: {len(EXPECTED_FINDINGS)}/12 (finding-rebaseline.json & spec-audit-delta-ledger.json)\n"
        "  - unconfirmed_reconciled: 387 CAMP-K + 604 CAMP-A..J = 991/991 (0 unaccounted)\n"
        f"  - capability_gate_matrix: {len(live_matrix)}/19 capabilities match live capability_matrix(profile='production')\n"
        f"  - privacy_data_inventory: {len(live_inv)}/15 stores match live aiagent_core.privacy.PRIVACY_DATA_INVENTORY"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
