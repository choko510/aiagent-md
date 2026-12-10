#!/usr/bin/env python3
"""Automated 14-point Quality Gate Validator for SPEC-AUDIT-01 (Section 30)."""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent
canon = json.loads((OUT / "canonical-requirements.json").read_text())
trace = json.loads((OUT / "requirement-traceability.json").read_text())
findings_doc = json.loads((OUT / "findings.json").read_text())
cov = json.loads((OUT / "audit-coverage.json").read_text())
camps = json.loads((OUT / "development-campaigns.json").read_text())
ext_gates = json.loads((OUT / "external-gates.json").read_text())

reqs = canon["requirements"]
entries = trace["entries"]
findings = findings_doc["findings"]
campaigns = camps["campaigns"]

results = []
def check(name, ok, detail=""):
    results.append((name, ok, detail))
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name}: {detail}")

# 1. No duplicate Requirement IDs
req_ids = [r["req_id"] for r in reqs]
check("G01_unique_requirement_ids", len(req_ids) == len(set(req_ids)), f"{len(req_ids)} unique")

# 2. No duplicate Finding IDs
f_ids = [f["finding_id"] for f in findings]
check("G02_unique_finding_ids", len(f_ids) == len(set(f_ids)), f"{len(f_ids)} unique")

# 3. Every Finding references valid Requirement ID(s)
req_set = set(req_ids)
bad_refs = [f["finding_id"] for f in findings if not f["requirement_ids"] or any(r not in req_set for r in f["requirement_ids"])]
check("G03_findings_valid_req_refs", len(bad_refs) == 0, f"invalid={len(bad_refs)}")

# 4. Every Active Requirement has a classification in traceability
trace_map = {e["requirement_id"]: e for e in entries}
missing_active = [r["req_id"] for r in reqs if r["specification_status"].startswith("ACTIVE") and (r["req_id"] not in trace_map or not trace_map[r["req_id"]].get("final_classification"))]
check("G04_all_active_reqs_classified", len(missing_active) == 0, f"missing={len(missing_active)}")

# 5. All required minimum deliverables exist
required_files = [
    "README.md", "baseline.md", "audit-methodology.md", "repository-inventory.json",
    "specification-inventory.json", "production-module-inventory.json", "open-pr-inventory.json",
    "canonical-requirements.json", "requirement-traceability.json", "specification-conflicts.md",
    "superseded-requirements.json", "provisional-and-deferred-features.json", "oss-adoption-matrix.json",
    "dependency-reality-audit.md", "unimplemented-oss-integrations.md", "findings.json",
    "findings-by-severity.md", "findings-by-domain.md", "dead-code-and-unused-integrations.json",
    "noop-and-placeholder-findings.json", "test-integrity-audit.md", "false-completion-cases.md",
    "client-platform-feature-parity.json", "ui-to-api-reachability.json", "external-gates.json",
    "review-results.json", "reproduction-evidence.json", "audit-coverage.json",
    "latest-main-delta-audit.md", "development-campaigns.json", "development-campaigns.md",
    "parallel-development-dag.md", "file-ownership-matrix.json", "production-completion-assessment.md",
    "final-report.md"
]
missing_files = [fn for fn in required_files if not (OUT / fn).exists()]
check("G05_all_minimum_deliverables_exist", len(missing_files) == 0, f"missing={missing_files}")

# 6. Fixed SHA present on all findings & traceability records
sha = "64cc9948cdb4f5ebab8084e2358809a7da663ceb"
bad_sha = sum(1 for f in findings if f.get("audited_commit") != sha) + sum(1 for e in entries if e.get("audited_sha") != sha)
check("G06_fixed_sha_present", bad_sha == 0, f"mismatches={bad_sha}")

# 7. External gates all have explicit reason
bad_eg = [g for g in ext_gates["gates"] if not str(g.get("reason", "")).strip()]
check("G07_external_gates_have_reasons", len(bad_eg) == 0, f"total={len(ext_gates['gates'])}, missing_reason={len(bad_eg)}")

# 8. SUPERSEDED requirements all have superseded_by
bad_sup = [r["req_id"] for r in reqs if r["specification_status"] == "SUPERSEDED" and not r.get("superseded_by")]
check("G08_superseded_has_replacement", len(bad_sup) == 0, f"missing={len(bad_sup)}")

# 9. IN_OPEN_PR findings all have PR numbers
bad_pr = [f["finding_id"] for f in findings if f["branch_status"] == "IN_OPEN_PR" and not f.get("existing_prs")]
check("G09_in_open_pr_has_pr_number", len(bad_pr) == 0, f"missing={len(bad_pr)}")

# 10. All P0/P1 findings have 2+ independent reviewers
bad_rev = [f["finding_id"] for f in findings if f["severity"] in ("P0", "P1") and len(f.get("reviewer_ids", [])) < 2]
check("G10_p0_p1_dual_independent_reviewers", len(bad_rev) == 0, f"under_reviewed={len(bad_rev)}")

# 11. No UNCONFIRMED items marked COMPLETE
bad_unconf = [e["requirement_id"] for e in entries if e["final_classification"] == "COMPLETE" and (e["implementation_status"] == "UNCONFIRMED" or e["reachability_status"] == "UNCONFIRMED")]
check("G11_no_unconfirmed_as_complete", len(bad_unconf) == 0, f"violations={len(bad_unconf)}")

# 12. Campaign DAG is acyclic (Kahn topological sort)
indeg = {c["campaign_id"]: 0 for c in campaigns}
adj = defaultdict(list)
for c in campaigns:
    for dep in c["depends_on"]:
        adj[dep].append(c["campaign_id"])
        indeg[c["campaign_id"]] += 1
q = [k for k, v in indeg.items() if v == 0]
visited = 0
while q:
    u = q.pop(0)
    visited += 1
    for v in adj[u]:
        indeg[v] -= 1
        if indeg[v] == 0:
            q.append(v)
check("G12_campaign_dag_acyclic", visited == len(campaigns), f"visited={visited}/{len(campaigns)}")

# 13. Zero Findings assigned to multiple Campaigns & all findings assigned
assigned = [fid for c in campaigns for fid in c["finding_ids"]]
dups = [k for k, v in Counter(assigned).items() if v > 1]
unassigned = set(f_ids) - set(assigned)
check("G13_findings_single_campaign_assignment", len(dups) == 0 and len(unassigned) == 0, f"dups={len(dups)}, unassigned={len(unassigned)}, assigned={len(assigned)}")

# 14. Coverage summary counts match source ledgers 100%
sev_actual = dict(sorted(Counter(f["severity"] for f in findings).items()))
cov_match = (
    cov["findings_summary"]["total"] == len(findings)
    and cov["findings_summary"]["by_severity"] == sev_actual
    and cov["requirement_coverage"]["total_atomic_requirements"] == len(entries)
)
check("G14_summary_counts_match_source_ledgers", cov_match, f"findings={len(findings)}, reqs={len(entries)}, sev={sev_actual}")

failed = [r for r in results if not r[1]]
print(f"\nQUALITY GATES SUMMARY: {len(results)-len(failed)}/{len(results)} PASSED")
sys.exit(1 if failed else 0)
