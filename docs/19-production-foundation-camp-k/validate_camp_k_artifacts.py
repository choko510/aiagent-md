#!/usr/bin/env python3
"""Authoritative validator for CAMP-K Phase K1/K2 & R16 closure artifacts."""

from __future__ import annotations

import importlib
import json
import sys
from collections import Counter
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

ALLOWED_CLOSURE_STATUSES: frozenset[str] = frozenset(
    {
        "CLOSED_VERIFIED_K1",
        "RECONCILED_CONTRACT_BASELINE_K1",
        "CLOSED_VERIFIED_K2",
        "UNCONFIRMED",
    }
)

VERIFIED_STATUSES: frozenset[str] = frozenset(
    {
        "CLOSED_VERIFIED_K1",
        "CLOSED_VERIFIED_K2",
    }
)

MIN_ARTIFACT_FILES = 25


def _resolve_python_symbol(dotted: str) -> bool:
    """Return True if a dotted Python module.symbol resolves to a live object."""
    parts = dotted.split(".")
    for idx in range(len(parts), 0, -1):
        mod_name = ".".join(parts[:idx])
        try:
            obj: object = importlib.import_module(mod_name)
            for attr in parts[idx:]:
                obj = getattr(obj, attr)
            return True
        except (ModuleNotFoundError, AttributeError):
            continue
    return False


def _verify_test_id(repo_root: Path, test_id: str, cache: dict[Path, str]) -> str | None:
    """Return an error string if test_id is malformed or its file/function is missing."""
    if "::" not in test_id:
        return f"invalid test_id format (missing '::'): {test_id}"
    rel_file, test_func = test_id.split("::", 1)
    test_func = test_func.split("[", 1)[0].strip()
    if not rel_file or not test_func:
        return f"empty file or function in test_id: {test_id}"
    test_path = repo_root / rel_file
    if not test_path.is_file():
        return f"referenced test file does not exist on disk: {rel_file}"
    content = cache.get(test_path)
    if content is None:
        content = test_path.read_text(encoding="utf-8")
        cache[test_path] = content
    if (
        f"def {test_func}(" not in content
        and f"async def {test_func}(" not in content
        and f"fn {test_func}(" not in content
    ):
        return f"referenced test function '{test_func}' not found in {rel_file}"
    return None


def main() -> int:
    docs_dir = Path(__file__).resolve().parent
    repo_root = docs_dir.parent.parent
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
        findings = doc.get("findings", [])
        found_ids = {f["finding_id"] for f in findings if isinstance(f, dict) and "finding_id" in f}
        if found_ids != expected_set:
            missing = sorted(expected_set - found_ids)
            extra = sorted(found_ids - expected_set)
            errors.append(f"{fname} findings mismatch: missing={missing}, extra={extra}")
        if doc.get("total_findings") != len(EXPECTED_FINDINGS):
            errors.append(f"{fname} total_findings={doc.get('total_findings')} != {len(EXPECTED_FINDINGS)}")
        if fname == "spec-audit-delta-ledger.json":
            actual_finding_counts = dict(Counter(f.get("post_camp_k_status") for f in findings if isinstance(f, dict)))
            declared_finding_counts = doc.get("post_camp_k_status_counts")
            if declared_finding_counts != actual_finding_counts:
                errors.append(
                    f"spec-audit-delta-ledger.json post_camp_k_status_counts={declared_finding_counts} "
                    f"!= actual {actual_finding_counts}"
                )

    # 4. Reconcile 387 + 604 == 991 & enforce R16-09 strict evidence integrity
    inv = parsed_json.get("unconfirmed-requirement-inventory.json")
    clo = parsed_json.get("unconfirmed-requirement-closure.json")
    ledger = parsed_json.get("spec-audit-delta-ledger.json")
    status_counts: Counter[str] = Counter()
    verified_symbols_checked: set[str] = set()
    verified_tests_checked: set[str] = set()

    if isinstance(inv, dict) and isinstance(clo, dict):
        camp_k_reqs = clo.get("camp_k_requirements", [])
        oos_reqs = clo.get("out_of_scope_requirements", [])
        inv_k_ids = {r["requirement_id"] for r in inv.get("camp_k_requirements", [])}
        inv_oos_ids = {r["requirement_id"] for r in inv.get("out_of_scope_requirements", [])}
        clo_k_ids = {r["requirement_id"] for r in camp_k_reqs}
        clo_oos_ids = {r["requirement_id"] for r in oos_reqs}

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

        symbol_cache: dict[str, bool] = {}
        test_file_cache: dict[Path, str] = {}
        for req in camp_k_reqs:
            req_id = req.get("requirement_id", "<unknown>")
            status = req.get("closure_status")
            exec_result = req.get("execution_result")
            if status not in ALLOWED_CLOSURE_STATUSES:
                errors.append(f"{req_id}: invalid closure_status '{status}'")
                continue
            status_counts[status] += 1

            if status in VERIFIED_STATUSES:
                for field in ("symbol", "caller", "callee", "pinned_sha", "test_id"):
                    val = req.get(field)
                    if not isinstance(val, str) or not val.strip():
                        errors.append(f"{req_id} ({status}): missing non-empty '{field}'")
                if exec_result != "PASS":
                    errors.append(f"{req_id} ({status}): execution_result='{exec_result}' != 'PASS'")

                sym = req.get("symbol")
                if isinstance(sym, str) and sym.strip():
                    if sym not in symbol_cache:
                        symbol_cache[sym] = _resolve_python_symbol(sym)
                    if not symbol_cache[sym]:
                        errors.append(f"{req_id} ({status}): symbol '{sym}' could not be resolved in live codebase")
                    else:
                        verified_symbols_checked.add(sym)

                tid = req.get("test_id")
                if isinstance(tid, str) and tid.strip():
                    test_err = _verify_test_id(repo_root, tid, test_file_cache)
                    if test_err:
                        errors.append(f"{req_id} ({status}): {test_err}")
                    else:
                        verified_tests_checked.add(tid)
            elif status == "RECONCILED_CONTRACT_BASELINE_K1":
                if exec_result != "CONTRACT_ONLY":
                    errors.append(
                        f"{req_id} (RECONCILED_CONTRACT_BASELINE_K1): execution_result='{exec_result}' != 'CONTRACT_ONLY'"
                    )
            elif status == "UNCONFIRMED":
                if exec_result != "UNCONFIRMED":
                    errors.append(f"{req_id} (UNCONFIRMED): execution_result='{exec_result}' != 'UNCONFIRMED'")

        # Strict bucket separation & summary count verification
        expected_status_dict = {
            "CLOSED_VERIFIED_K1": status_counts["CLOSED_VERIFIED_K1"],
            "RECONCILED_CONTRACT_BASELINE_K1": status_counts["RECONCILED_CONTRACT_BASELINE_K1"],
            "CLOSED_VERIFIED_K2": status_counts["CLOSED_VERIFIED_K2"],
            "UNCONFIRMED": status_counts["UNCONFIRMED"],
        }
        if sum(expected_status_dict.values()) != 387:
            errors.append(f"CAMP-K status buckets sum to {sum(expected_status_dict.values())} != 387")
        if clo.get("camp_k_counts_by_closure_status") != expected_status_dict:
            errors.append(
                f"unconfirmed-requirement-closure.json camp_k_counts_by_closure_status="
                f"{clo.get('camp_k_counts_by_closure_status')} != actual {expected_status_dict}"
            )
        runtime_verified_total = expected_status_dict["CLOSED_VERIFIED_K1"] + expected_status_dict["CLOSED_VERIFIED_K2"]
        if clo.get("camp_k_runtime_verified_count") != runtime_verified_total:
            errors.append(
                f"camp_k_runtime_verified_count={clo.get('camp_k_runtime_verified_count')} != {runtime_verified_total}"
            )
        if clo.get("camp_k_contract_reconciled_only_count") != expected_status_dict["RECONCILED_CONTRACT_BASELINE_K1"]:
            errors.append("camp_k_contract_reconciled_only_count mismatch with RECONCILED_CONTRACT_BASELINE_K1")
        if clo.get("camp_k_unconfirmed_downgraded_count") != expected_status_dict["UNCONFIRMED"]:
            errors.append("camp_k_unconfirmed_downgraded_count mismatch with UNCONFIRMED")

        # Cross-check spec-audit-delta-ledger.json unconfirmed_closure_summary
        if isinstance(ledger, dict):
            ledger_summary = ledger.get("unconfirmed_closure_summary")
            if not isinstance(ledger_summary, dict):
                errors.append("spec-audit-delta-ledger.json missing unconfirmed_closure_summary")
            elif ledger_summary.get("camp_k_counts_by_closure_status") != expected_status_dict:
                errors.append(
                    f"spec-audit-delta-ledger.json unconfirmed_closure_summary mismatch: "
                    f"{ledger_summary.get('camp_k_counts_by_closure_status')} != {expected_status_dict}"
                )
    else:
        errors.append("Missing unconfirmed-requirement-inventory.json or unconfirmed-requirement-closure.json")

    # 5. capability-gate-matrix.json matches live capability_matrix(profile="production")
    live_matrix: list[object] = []
    try:
        from aiagent_core.capability_gate import capability_matrix

        live_matrix = capability_matrix(profile="production")
        saved_matrix = parsed_json.get("capability-gate-matrix.json")
        if saved_matrix != live_matrix:
            errors.append("capability-gate-matrix.json does not match live capability_matrix(profile='production')")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"Failed live capability_matrix verification: {exc}")

    # 6. privacy-data-inventory.json matches live aiagent_core.privacy.get_privacy_inventory() dynamically
    live_inv: list[object] = []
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
        f"  - camp_k_strict_buckets: CLOSED_VERIFIED_K1={status_counts['CLOSED_VERIFIED_K1']}, "
        f"RECONCILED_CONTRACT_BASELINE_K1={status_counts['RECONCILED_CONTRACT_BASELINE_K1']}, "
        f"CLOSED_VERIFIED_K2={status_counts['CLOSED_VERIFIED_K2']}, "
        f"UNCONFIRMED={status_counts['UNCONFIRMED']}\n"
        f"  - verified_evidence_integrity: {len(verified_symbols_checked)} live symbols & "
        f"{len(verified_tests_checked)} test IDs verified on disk\n"
        f"  - capability_gate_matrix: {len(live_matrix)}/{len(live_matrix)} capabilities match live capability_matrix(profile='production')\n"
        f"  - privacy_data_inventory: {len(live_inv)}/{len(live_inv)} stores match live aiagent_core.privacy.PRIVACY_DATA_INVENTORY"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
