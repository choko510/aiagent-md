"""Bounded automated repair & re-render loop with content fidelity invariant and safe rollback (R4 / SPEC-GAP-0065)."""

from __future__ import annotations

import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Literal

from .contracts import (
    ArtifactFormat,
    ArtifactGenError,
    GenerationLimits,
    json_deepcopy_dict,
    validate_plan,
)
from .worker import ArtifactWorker, WorkerResult

_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?:,\d{3})*(?:\.\d+)?%?")
_CITATION_TOKEN_RE = re.compile(r"\[(?:ev|ref|cite|出典|根拠|src)?[^\]]{1,40}\]")


@dataclass(frozen=True, slots=True)
class RepairBounds:
    max_repair_rounds: int = 2
    repair_timeout_sec: float = 20.0
    max_candidate_bytes: int = 25 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class RepairAction:
    defect_code: str
    location: str
    action: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "defectCode": self.defect_code,
            "location": self.location,
            "action": self.action,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class RepairPlan:
    round_number: int
    actions: list[RepairAction] = field(default_factory=list)
    target_defects: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "roundNumber": self.round_number,
            "actions": [a.to_dict() for a in self.actions],
            "targetDefects": list(self.target_defects),
        }


def _collect_plan_fidelity_tokens(
    fmt: ArtifactFormat, plan: dict[str, Any]
) -> tuple[Counter[str], Counter[str], list[list[str]], list[str]]:
    """Extract numeric tokens, citation tokens, table rows, and core text chunks for fidelity verification."""
    numbers: Counter[str] = Counter()
    citations: Counter[str] = Counter()
    table_rows: list[list[str]] = []
    texts: list[str] = []

    def _scan_text(t: str) -> None:
        if not t:
            return
        texts.append(t)
        for m in _NUMBER_TOKEN_RE.findall(t):
            numbers[m] += 1
        for c in _CITATION_TOKEN_RE.findall(t):
            citations[c] += 1

    _scan_text(str(plan.get("title") or ""))
    if plan.get("subtitle"):
        _scan_text(str(plan["subtitle"]))

    if fmt == "pptx":
        for slide in plan.get("slides", []):
            _scan_text(str(slide.get("title") or ""))
            if slide.get("subtitle"):
                _scan_text(str(slide["subtitle"]))
            for b in slide.get("bullets") or []:
                _scan_text(str(b))
            if slide.get("speakerNotes"):
                _scan_text(str(slide["speakerNotes"]))
            tbl = slide.get("table")
            if isinstance(tbl, dict):
                hdrs = [str(h) for h in tbl.get("headers") or []]
                table_rows.append(hdrs)
                for h in hdrs:
                    _scan_text(h)
                for r in tbl.get("rows") or []:
                    row_strs = [str(x) for x in r]
                    table_rows.append(row_strs)
                    for x in row_strs:
                        _scan_text(x)
            chart = slide.get("chart")
            if isinstance(chart, dict):
                for s in chart.get("series") or []:
                    for v in s.get("values") or []:
                        numbers[str(float(v))] += 1
    elif fmt in {"docx", "pdf"}:
        for blk in plan.get("blocks", []):
            kind = blk.get("kind")
            if kind in {"heading", "paragraph"}:
                _scan_text(str(blk.get("text") or ""))
            elif kind == "table":
                hdrs = [str(h) for h in blk.get("headers") or []]
                table_rows.append(hdrs)
                for h in hdrs:
                    _scan_text(h)
                for r in blk.get("rows") or []:
                    row_strs = [str(x) for x in r]
                    table_rows.append(row_strs)
                    for x in row_strs:
                        _scan_text(x)
    elif fmt == "html":
        for sec in plan.get("sections", []):
            _scan_text(str(sec.get("heading") or ""))
            for p in sec.get("paragraphs") or []:
                _scan_text(str(p))
            tbl = sec.get("table")
            if isinstance(tbl, dict):
                hdrs = [str(h) for h in tbl.get("headers") or []]
                table_rows.append(hdrs)
                for h in hdrs:
                    _scan_text(h)
                for r in tbl.get("rows") or []:
                    row_strs = [str(x) for x in r]
                    table_rows.append(row_strs)
                    for x in row_strs:
                        _scan_text(x)
    elif fmt == "xlsx":
        for sheet in plan.get("sheets", []):
            for row in sheet.get("rows") or []:
                row_strs: list[str] = []
                for cell in row:
                    if isinstance(cell, dict):
                        if cell.get("kind") == "formula":
                            row_strs.append(str(cell.get("formula") or ""))
                            _scan_text(str(cell.get("formula") or ""))
                        elif cell.get("value") is not None:
                            row_strs.append(str(cell["value"]))
                            _scan_text(str(cell["value"]))
                    elif cell is not None:
                        row_strs.append(str(cell))
                        if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                            numbers[str(float(cell))] += 1
                        else:
                            _scan_text(str(cell))
                if any(row_strs):
                    table_rows.append(row_strs)

    return numbers, citations, table_rows, texts


def verify_content_fidelity(
    fmt: ArtifactFormat,
    original_plan: dict[str, Any],
    candidate_plan: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Enforce content fidelity invariant: repair MUST NOT drop numbers, table data, citations, or core text."""
    orig_nums, orig_cites, orig_tables, orig_texts = _collect_plan_fidelity_tokens(fmt, original_plan)
    cand_nums, cand_cites, cand_tables, cand_texts = _collect_plan_fidelity_tokens(fmt, candidate_plan)

    violations: list[str] = []

    for num_tok, cnt in orig_nums.items():
        if cand_nums[num_tok] < cnt:
            violations.append(f"NUMERIC_VALUE_DROPPED:{num_tok}")

    for cite_tok, cnt in orig_cites.items():
        if cand_cites[cite_tok] < cnt:
            violations.append(f"CITATION_DROPPED:{cite_tok}")

    for row in orig_tables:
        if row not in cand_tables:
            violations.append("TABLE_DATA_ALTERED")
            break

    # Verify core non-whitespace text length did not shrink (splitting preserves >= 100% of characters).
    orig_compact = "".join(re.sub(r"\s+", "", t) for t in orig_texts)
    cand_compact = "".join(re.sub(r"\s+", "", t) for t in cand_texts)
    if len(cand_compact) < len(orig_compact):
        violations.append(f"CORE_TEXT_SHRUNK:{len(orig_compact)}->{len(cand_compact)}")

    return len(violations) == 0, violations


def _split_long_text_preserving_content(text: str, max_chunk: int) -> list[str]:
    """Split a long string into chunks <= max_chunk without dropping a single character."""
    if len(text) <= max_chunk:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_chunk:
        window = remaining[:max_chunk]
        split_at = -1
        for sep in ("\n", "。", ". ", "、", ", ", " "):
            pos = window.rfind(sep)
            if pos >= max_chunk // 3:
                split_at = pos + len(sep)
                break
        if split_at <= 0:
            split_at = max_chunk
        chunks.append(remaining[:split_at].strip() or remaining[:split_at])
        remaining = remaining[split_at:].lstrip() if remaining[split_at:].strip() else remaining[split_at:]
    if remaining:
        chunks.append(remaining)
    return chunks


def _parse_1based_index(location: str, prefix: str) -> int | None:
    if location.startswith(prefix):
        tail = location[len(prefix) :].split("!", 1)[0]
        if tail.isdigit():
            return int(tail) - 1
    return None


def plan_and_apply_repairs(
    fmt: ArtifactFormat,
    plan_dict: dict[str, Any],
    defects: list[dict[str, Any]],
    *,
    round_number: int = 1,
) -> tuple[dict[str, Any], RepairPlan]:
    """Build a layout/structural repair plan from real inspection defects without altering core content."""
    candidate = json_deepcopy_dict(plan_dict)
    actions: list[RepairAction] = []
    repairable = [d for d in defects if d.get("repairable")]

    if fmt == "pptx":
        slides: list[dict[str, Any]] = list(candidate.get("slides", []))
        new_slides: list[dict[str, Any]] = []
        overflow_indices = {
            idx
            for d in repairable
            if d.get("code") in {"TEXT_OVERFLOW", "VISUAL_CLIPPING_OVERFLOW"}
            and (idx := _parse_1based_index(str(d.get("location") or ""), "slide:")) is not None
        }
        blank_indices = {
            idx
            for d in repairable
            if d.get("code") in {"BLANK_SLIDE", "VISUAL_BLANK_PAGE"}
            and (idx := _parse_1based_index(str(d.get("location") or ""), "slide:")) is not None
        }
        missing_title_indices = {
            idx
            for d in repairable
            if d.get("code") == "MISSING_TITLE"
            and (idx := _parse_1based_index(str(d.get("location") or ""), "slide:")) is not None
        }

        for idx, slide in enumerate(slides):
            # 1. Remove completely blank slides (only if zero content and not the only slide)
            if idx in blank_indices and len(slides) > 1:
                has_content = bool(
                    slide.get("bullets")
                    or slide.get("table")
                    or slide.get("chart")
                    or slide.get("image")
                    or slide.get("subtitle")
                )
                if not has_content and slide.get("layout") == "blank":
                    slide["layout"] = "title_content"
                    actions.append(
                        RepairAction(
                            defect_code="BLANK_SLIDE",
                            location=f"slide:{idx + 1}",
                            action="normalize_layout",
                            description=f"Changed empty blank slide {idx + 1} layout to title_content preserving title",
                        )
                    )
                if slide.get("layout") == "blank":
                    slide["layout"] = "title_content"
                    actions.append(
                        RepairAction(
                            defect_code="BLANK_SLIDE",
                            location=f"slide:{idx + 1}",
                            action="normalize_layout",
                            description=f"Changed slide {idx + 1} layout from blank to title_content",
                        )
                    )

            # 2. Missing title repair
            if idx in missing_title_indices and not str(slide.get("title") or "").strip():
                slide["title"] = str(candidate.get("title") or f"Slide {idx + 1}")
                actions.append(
                    RepairAction(
                        defect_code="MISSING_TITLE",
                        location=f"slide:{idx + 1}",
                        action="restore_title",
                        description=f"Restored missing title on slide {idx + 1}",
                    )
                )

            # 3. Overflowing bullets/text -> split cleanly across continuation slides (zero content dropped)
            if idx in overflow_indices:
                raw_bullets = list(slide.get("bullets") or [])
                expanded_bullets: list[str] = []
                for b in raw_bullets:
                    expanded_bullets.extend(_split_long_text_preserving_content(str(b), 160))
                max_bullets_per_slide = 5
                max_chars_per_slide = 480
                groups: list[list[str]] = []
                cur_group: list[str] = []
                cur_chars = 0
                for b in expanded_bullets:
                    if cur_group and (len(cur_group) >= max_bullets_per_slide or cur_chars + len(b) > max_chars_per_slide):
                        groups.append(cur_group)
                        cur_group = [b]
                        cur_chars = len(b)
                    else:
                        cur_group.append(b)
                        cur_chars += len(b)
                if cur_group:
                    groups.append(cur_group)

                if len(groups) > 1:
                    first = dict(slide)
                    first["bullets"] = groups[0]
                    new_slides.append(first)
                    base_title = str(slide.get("title") or f"Slide {idx + 1}")
                    for part_idx, grp in enumerate(groups[1:], start=2):
                        cont: dict[str, Any] = {
                            "layout": "title_content",
                            "title": f"{base_title} ({part_idx}/{len(groups)})",
                            "bullets": grp,
                        }
                        new_slides.append(cont)
                    actions.append(
                        RepairAction(
                            defect_code="TEXT_OVERFLOW",
                            location=f"slide:{idx + 1}",
                            action="split_overflowing_slide",
                            description=f"Split overflowing slide {idx + 1} into {len(groups)} slides preserving all content",
                        )
                    )
                    continue

            new_slides.append(slide)

        for i, s in enumerate(new_slides, start=1):
            if s.get("slideNumber") is not None:
                s["slideNumber"] = i
        candidate["slides"] = new_slides

    elif fmt == "pdf":
        blocks: list[dict[str, Any]] = list(candidate.get("blocks", []))
        repaired_blocks: list[dict[str, Any]] = []
        has_blank = any(d.get("code") in {"BLANK_PAGE", "VISUAL_BLANK_PAGE"} for d in repairable)
        has_overflow = any(d.get("code") in {"TEXT_OVERFLOW", "VISUAL_CLIPPING_OVERFLOW"} for d in repairable)

        prev_was_break = True  # Also strips leading page_break
        for idx, blk in enumerate(blocks):
            if has_blank and blk.get("kind") == "page_break":
                if prev_was_break:
                    actions.append(
                        RepairAction(
                            defect_code="BLANK_PAGE",
                            location=f"block:{idx + 1}",
                            action="remove_redundant_page_break",
                            description="Removed redundant page break causing blank PDF page",
                        )
                    )
                    continue
                prev_was_break = True
                repaired_blocks.append(blk)
                continue
            prev_was_break = False

            if has_overflow and blk.get("kind") == "paragraph" and len(str(blk.get("text") or "")) > 2400:
                parts = _split_long_text_preserving_content(str(blk["text"]), 1800)
                for p in parts:
                    repaired_blocks.append({"kind": "paragraph", "text": p})
                actions.append(
                    RepairAction(
                        defect_code="TEXT_OVERFLOW",
                        location=f"block:{idx + 1}",
                        action="split_long_paragraph",
                        description=f"Split oversized PDF paragraph into {len(parts)} blocks",
                    )
                )
                continue
            repaired_blocks.append(blk)

        # Strip trailing page_break causing empty last page
        if has_blank:
            while len(repaired_blocks) > 1 and repaired_blocks[-1].get("kind") == "page_break":
                repaired_blocks.pop()
                actions.append(
                    RepairAction(
                        defect_code="BLANK_PAGE",
                        location="page:last",
                        action="remove_trailing_page_break",
                        description="Removed trailing page break causing blank final PDF page",
                    )
                )
        candidate["blocks"] = repaired_blocks

    elif fmt == "docx":
        blocks = list(candidate.get("blocks", []))
        repaired_blocks = []
        has_overflow = any(d.get("code") in {"TEXT_OVERFLOW", "VISUAL_CLIPPING_OVERFLOW"} for d in repairable)
        has_blank = any(d.get("code") in {"BLANK_PAGE", "BLANK_SECTION", "VISUAL_BLANK_PAGE"} for d in repairable)
        for idx, blk in enumerate(blocks):
            if has_blank and blk.get("kind") == "paragraph" and not str(blk.get("text") or "").strip():
                actions.append(
                    RepairAction(
                        defect_code="BLANK_SECTION",
                        location=f"block:{idx + 1}",
                        action="remove_empty_paragraph",
                        description="Removed empty paragraph block",
                    )
                )
                continue
            if has_overflow and blk.get("kind") == "paragraph" and len(str(blk.get("text") or "")) > 3200:
                parts = _split_long_text_preserving_content(str(blk["text"]), 2400)
                for p in parts:
                    repaired_blocks.append({"kind": "paragraph", "text": p, "bold": bool(blk.get("bold", False))})
                actions.append(
                    RepairAction(
                        defect_code="TEXT_OVERFLOW",
                        location=f"block:{idx + 1}",
                        action="split_long_paragraph",
                        description=f"Split oversized DOCX paragraph into {len(parts)} blocks",
                    )
                )
                continue
            repaired_blocks.append(blk)
        if repaired_blocks:
            candidate["blocks"] = repaired_blocks

    elif fmt == "html":
        sections: list[dict[str, Any]] = list(candidate.get("sections", []))
        has_overflow = any(d.get("code") == "TEXT_OVERFLOW" for d in repairable)
        if has_overflow:
            for s_idx, sec in enumerate(sections):
                new_ps: list[str] = []
                changed = False
                for p in list(sec.get("paragraphs") or []):
                    if len(str(p)) > 3200:
                        new_ps.extend(_split_long_text_preserving_content(str(p), 2400))
                        changed = True
                    else:
                        new_ps.append(str(p))
                if changed:
                    sec["paragraphs"] = new_ps
                    actions.append(
                        RepairAction(
                            defect_code="TEXT_OVERFLOW",
                            location=f"section:{s_idx + 1}",
                            action="split_long_paragraph",
                            description=f"Split oversized HTML paragraph in section {s_idx + 1}",
                        )
                    )
            candidate["sections"] = sections

    elif fmt == "xlsx":
        sheets = list(candidate.get("sheets", []))
        for d in repairable:
            if d.get("code") == "INVALID_CHART_REF":
                sname = str(d.get("details", {}).get("sheet") or "")
                for s in sheets:
                    if s.get("name") == sname and isinstance(s.get("chart"), dict):
                        max_r = max(2, len(s.get("rows") or []))
                        s["chart"]["categoriesRange"] = f"A2:A{max_r}"
                        s["chart"]["valuesRange"] = f"B2:B{max_r}"
                        actions.append(
                            RepairAction(
                                defect_code="INVALID_CHART_REF",
                                location=f"sheet:{sname}",
                                action="clamp_chart_range",
                                description=f"Clamped chart range on sheet {sname} to row {max_r}",
                            )
                        )
        candidate["sheets"] = sheets

    return candidate, RepairPlan(round_number=round_number, actions=actions, target_defects=repairable)


def _defect_score(res: WorkerResult) -> tuple[int, int]:
    """Return (error_defect_count, total_defect_count) for monotonic quality comparison."""
    defects = list(res.inspection.defects or [])
    errors = sum(1 for d in defects if d.get("severity") == "error")
    return errors, len(defects)


def run_bounded_repair_loop(
    *,
    worker: ArtifactWorker,
    fmt: ArtifactFormat,
    original_plan_dict: dict[str, Any],
    initial_result: WorkerResult,
    images: dict[str, bytes],
    parent_artifact_id: str | None,
    limits: GenerationLimits,
    timeout_seconds: float,
    bounds: RepairBounds | None = None,
    cancel_event: threading.Event | None = None,
    repair_planner: Any = None,
) -> tuple[WorkerResult, dict[str, Any], dict[str, Any]]:
    """Run bounded repair & re-render loop, recording original, candidates, verified, and rejected revisions."""
    eff_bounds = bounds or RepairBounds(max_candidate_bytes=limits.max_output_bytes)
    t_start = time.monotonic()
    deadline = t_start + min(eff_bounds.repair_timeout_sec, max(1.0, float(timeout_seconds)))

    orig_err, orig_tot = _defect_score(initial_result)
    original_artifact_meta: dict[str, Any] = {
        "sha256": initial_result.manifest.sha256,
        "byteSize": initial_result.manifest.byte_size,
        "defectCount": orig_tot,
        "errorDefectCount": orig_err,
        "passed": initial_result.inspection.passed,
    }

    best_result = initial_result
    best_plan = json_deepcopy_dict(original_plan_dict)
    best_round = 0
    repair_candidates: list[dict[str, Any]] = []
    rejected_revisions: list[dict[str, Any]] = []
    rounds_attempted = 0
    rolled_back = False

    planner_fn = repair_planner or plan_and_apply_repairs

    for round_idx in range(1, max(0, eff_bounds.max_repair_rounds) + 1):
        repairable_defects = [d for d in (best_result.inspection.defects or []) if d.get("repairable")]
        if not repairable_defects:
            break
        if cancel_event is not None and cancel_event.is_set():
            break
        if time.monotonic() >= deadline:
            break

        rounds_attempted += 1
        candidate_plan, repair_plan = planner_fn(fmt, best_plan, repairable_defects, round_number=round_idx)
        if not repair_plan.actions:
            break

        # 1. Pre-render content fidelity check
        fidelity_ok, fidelity_violations = verify_content_fidelity(fmt, original_plan_dict, candidate_plan)
        if not fidelity_ok:
            rej = {
                "roundNumber": round_idx,
                "status": "REJECTED",
                "reason": f"CONTENT_FIDELITY_VIOLATION:{','.join(fidelity_violations)}",
                "sha256": None,
                "byteSize": 0,
                "defectCount": None,
                "errorDefectCount": None,
                "actions": [a.to_dict() for a in repair_plan.actions],
                "fidelityPreserved": False,
            }
            repair_candidates.append(rej)
            rejected_revisions.append(rej)
            rolled_back = True
            break

        # 2. Validate candidate plan & re-render through worker (which also re-inspects via inspect_artifact)
        remaining_timeout = max(0.5, deadline - time.monotonic())
        try:
            validate_plan(fmt, candidate_plan)
            cand_res = worker.execute(
                fmt=fmt,
                plan_dict=candidate_plan,
                images=images,
                parent_artifact_id=parent_artifact_id,
                limits=limits,
                timeout_seconds=min(timeout_seconds, remaining_timeout),
                cancel_event=cancel_event,
                allow_defects=True,
            )
        except ArtifactGenError as exc:
            rej = {
                "roundNumber": round_idx,
                "status": "REJECTED",
                "reason": f"RERENDER_OR_REINSPECT_FAILED:{exc.code}",
                "sha256": None,
                "byteSize": 0,
                "defectCount": None,
                "errorDefectCount": None,
                "actions": [a.to_dict() for a in repair_plan.actions],
                "fidelityPreserved": True,
            }
            repair_candidates.append(rej)
            rejected_revisions.append(rej)
            rolled_back = True
            break

        if cand_res.manifest.byte_size > eff_bounds.max_candidate_bytes:
            rej = {
                "roundNumber": round_idx,
                "status": "REJECTED",
                "reason": "CANDIDATE_EXCEEDED_BYTE_BUDGET",
                "sha256": cand_res.manifest.sha256,
                "byteSize": cand_res.manifest.byte_size,
                "defectCount": len(cand_res.inspection.defects),
                "errorDefectCount": _defect_score(cand_res)[0],
                "actions": [a.to_dict() for a in repair_plan.actions],
                "fidelityPreserved": True,
            }
            repair_candidates.append(rej)
            rejected_revisions.append(rej)
            rolled_back = True
            break

        best_err, best_tot = _defect_score(best_result)
        cand_err, cand_tot = _defect_score(cand_res)

        regressed = (
            (best_result.inspection.passed and not cand_res.inspection.passed)
            or cand_err > best_err
            or cand_tot > best_tot
        )
        improved = (
            (not best_result.inspection.passed and cand_res.inspection.passed)
            or cand_err < best_err
            or cand_tot < best_tot
        )

        if regressed or not improved:
            reason = "DEFECT_COUNT_INCREASED_OR_REGRESSED" if regressed else "NO_DEFECT_REDUCTION"
            rej = {
                "roundNumber": round_idx,
                "status": "REJECTED",
                "reason": reason,
                "sha256": cand_res.manifest.sha256,
                "byteSize": cand_res.manifest.byte_size,
                "defectCount": cand_tot,
                "errorDefectCount": cand_err,
                "actions": [a.to_dict() for a in repair_plan.actions],
                "fidelityPreserved": True,
            }
            repair_candidates.append(rej)
            rejected_revisions.append(rej)
            rolled_back = True
            break

        acc: dict[str, Any] = {
            "roundNumber": round_idx,
            "status": "ACCEPTED",
            "reason": "DEFECTS_REDUCED_FIDELITY_PRESERVED",
            "sha256": cand_res.manifest.sha256,
            "byteSize": cand_res.manifest.byte_size,
            "defectCount": cand_tot,
            "errorDefectCount": cand_err,
            "actions": [a.to_dict() for a in repair_plan.actions],
            "fidelityPreserved": True,
        }
        repair_candidates.append(acc)
        best_result = cand_res
        best_plan = candidate_plan
        best_round = round_idx

        if best_result.inspection.passed and not any(d.get("repairable") for d in best_result.inspection.defects):
            break

    final_err, final_tot = _defect_score(best_result)
    source: Literal["original", "repaired"] = "repaired" if best_round > 0 else "original"
    repair_state: dict[str, Any] = {
        "originalArtifact": original_artifact_meta,
        "repairCandidates": repair_candidates,
        "verifiedRevision": {
            "source": source,
            "roundNumber": best_round,
            "sha256": best_result.manifest.sha256,
            "byteSize": best_result.manifest.byte_size,
            "defectCount": final_tot,
            "errorDefectCount": final_err,
            "passed": best_result.inspection.passed,
        },
        "rejectedRevisions": rejected_revisions,
        "roundsAttempted": rounds_attempted,
        "repaired": best_round > 0,
        "rolledBack": rolled_back,
        "elapsedSeconds": round(time.monotonic() - t_start, 4),
    }
    return best_result, best_plan, repair_state
