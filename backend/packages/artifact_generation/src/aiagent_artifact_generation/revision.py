"""Structured revision planning, instruction-driven targeted edits, and version diffing (R5 / SPEC-GAP-0067)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from aiagent_domain.canonical import canonical_json

from .contracts import (
    ArtifactFormat,
    ArtifactGenError,
    RevisionRequestV1,
    json_deepcopy_dict,
    sanitize_filename,
    validate_plan,
)

_UNSUPPORTED_FEATURE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:vba|macro|macros|activex|ole)\b|マクロ", re.IGNORECASE), "macros_or_vba"),
    (re.compile(r"\b(?:animation|animations|transition|transitions)\b|アニメーション|画面切り替え", re.IGNORECASE), "slide_animations_or_transitions"),
    (re.compile(r"\b(?:embed\s+video|audio\s+track|sound\s+effect|mp4|mp3)\b|動画埋め込み|音声埋め込み", re.IGNORECASE), "embedded_video_or_audio"),
    (re.compile(r"\b(?:javascript|script\s+tag|external\s+url|hyperlink\s+to\s+http)\b|外部リンク|外部URL", re.IGNORECASE), "scripts_or_external_urls"),
    (re.compile(r"\b(?:password\s+protect|encrypt\s+pdf\s+password|digital\s+signature)\b|パスワード保護|電子署名", re.IGNORECASE), "document_password_or_signature"),
)

_CELL_COORD_RE = re.compile(r"^([A-Z]{1,3})([1-9][0-9]{0,4})$")


@dataclass(frozen=True, slots=True)
class RevisionPlan:
    parent_artifact_id: str | None
    instruction: str | None
    target_scope: list[str] = field(default_factory=list)
    change_set: list[dict[str, Any]] = field(default_factory=list)
    preserved_elements: list[str] = field(default_factory=list)
    unsupported_elements: list[str] = field(default_factory=list)
    requires_regeneration: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "parentArtifactId": self.parent_artifact_id,
            "instruction": self.instruction,
            "targetScope": list(self.target_scope),
            "changeSet": list(self.change_set),
            "preservedElements": list(self.preserved_elements),
            "unsupportedElements": list(self.unsupported_elements),
            "requiresRegeneration": self.requires_regeneration,
        }


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_cell_coord(coord: str) -> tuple[int, int]:
    m = _CELL_COORD_RE.fullmatch(coord.strip().upper())
    if m is None:
        raise ArtifactGenError("INVALID_REQUEST", f"invalid cell coordinate: {coord}")
    col_idx = _col_letters_to_index(m.group(1))
    row_idx = int(m.group(2)) - 1
    return row_idx, col_idx


def _parse_scalar_cell_value(raw_val: str) -> Any:
    s = raw_val.strip()
    if s.startswith("="):
        return {"kind": "formula", "formula": s}
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    num_candidate = s.replace(",", "")
    if re.fullmatch(r"-?\d+", num_candidate):
        return int(num_candidate)
    if re.fullmatch(r"-?\d+\.\d+", num_candidate):
        return float(num_candidate)
    return s


def _strip_quotes(text: str) -> str:
    t = text.strip()
    pairs = [("「", "」"), ("『", "』"), ('"', '"'), ("'", "'")]
    for left, right in pairs:
        if len(t) >= 2 and t.startswith(left) and t.endswith(right):
            return t[1:-1].strip()
    return t


def _detect_unsupported_elements(instruction: str | None) -> list[str]:
    if not instruction:
        return []
    found: list[str] = []
    for pat, label in _UNSUPPORTED_FEATURE_PATTERNS:
        if pat.search(instruction):
            found.append(label)
    return found


def _extract_replace_pair(instruction: str) -> tuple[str, str] | None:
    patterns = [
        r"[「『\"']([^」』\"']+)[」』\"']\s*を\s*[「『\"']([^」』\"']+)[」』\"']\s*に(?:変更|置換|書き換え|更新)",
        r"replace\s+[\"']([^\"']+)[\"']\s+with\s+[\"']([^\"']+)[\"']",
    ]
    for pat in patterns:
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            return m.group(1).strip(), m.group(2).strip()
    return None


def _extract_title_change(instruction: str) -> str | None:
    patterns = [
        r"タイトル(?:を)?\s*[「『\"']([^」』\"']+)[」』\"']\s*(?:に変更|に更新|にする|へ変更)?",
        r"タイトルを\s*([^\s、。,.]+?)(?:に変更|に更新|にする|へ変更)",
        r"(?:change|update|rename|set)\s+(?:the\s+)?title\s+to\s+[\"']([^\"']+)[\"']",
        r"(?:change|update|rename|set)\s+(?:the\s+)?title\s+to\s+([^\n.;,]+)",
    ]
    for pat in patterns:
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            val = _strip_quotes(m.group(1))
            if val:
                return val
    return None


def _extract_subtitle_change(instruction: str) -> str | None:
    patterns = [
        r"サブタイトル(?:を)?\s*[「『\"']([^」』\"']+)[」』\"']\s*(?:に変更|に更新|にする)?",
        r"(?:change|update|set)\s+(?:the\s+)?subtitle\s+to\s+[\"']([^\"']+)[\"']",
        r"(?:change|update|set)\s+(?:the\s+)?subtitle\s+to\s+([^\n.;,]+)",
    ]
    for pat in patterns:
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            val = _strip_quotes(m.group(1))
            if val:
                return val
    return None


def _extract_addition_text(instruction: str) -> str | None:
    patterns = [
        r"[「『\"']([^」』\"']+)[」』\"']\s*(?:を|という項目を|という段落を|という箇条書きを)?(?:追加|追記|挿入)",
        r"(?:追加|追記|挿入)\s*[:：]\s*(.+)",
        r"(?:add|append|insert)\s+(?:a\s+)?(?:bullet|point|item|paragraph|line|text|note)?\s*[\"']([^\"']+)[\"']",
        r"(?:add|append|insert)\s+(?:a\s+)?(?:bullet|point|item|paragraph|line|text|note)\s*[:：]?\s+([^\n.;]+)",
    ]
    for pat in patterns:
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            val = _strip_quotes(m.group(1))
            if val:
                return val
    return None


def _extract_body_replacement(instruction: str) -> str | None:
    patterns = [
        r"(?:本文|内容|テキスト)(?:を)?\s*[「『\"']([^」』\"']+)[」』\"']\s*(?:に変更|に更新|に書き換え)?",
        r"(?:change|update|set)\s+(?:the\s+)?(?:body|content|text|paragraph)\s+to\s+[\"']([^\"']+)[\"']",
    ]
    for pat in patterns:
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            val = _strip_quotes(m.group(1))
            if val:
                return val
    return None


def _extract_notes_change(instruction: str) -> str | None:
    patterns = [
        r"(?:スピーカーノート|発表者ノート|ノート)(?:を)?\s*[「『\"']([^」』\"']+)[」』\"']\s*(?:に変更|に更新|に設定)?",
        r"(?:change|update|set)\s+(?:speaker\s+)?notes?\s+to\s+[\"']([^\"']+)[\"']",
    ]
    for pat in patterns:
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            val = _strip_quotes(m.group(1))
            if val:
                return val
    return None


def _resolve_pptx_target_slide(instruction: str, num_slides: int) -> int | None:
    for pat in (
        r"スライド\s*(\d+)",
        r"slide\s*#?\s*(\d+)",
        r"(\d+)\s*枚目",
        r"(\d+)\s*番目のスライド",
    ):
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            n = int(m.group(1))
            if n < 1 or n > num_slides:
                raise ArtifactGenError(
                    "INVALID_REQUEST",
                    f"slideNumber {n} out of range (1..{num_slides})",
                )
            return n - 1
    if re.search(r"最後のスライド|最終スライド|\blast\s+slide\b", instruction, re.IGNORECASE):
        return num_slides - 1
    if re.search(r"最初のスライド|表紙スライド|\bfirst\s+slide\b", instruction, re.IGNORECASE):
        return 0
    return None


def _apply_pptx_instruction(
    merged: dict[str, Any],
    instruction: str,
    target_scope: list[str],
    change_set: list[dict[str, Any]],
) -> None:
    slides: list[dict[str, Any]] = list(merged.get("slides", []))
    if not slides:
        return

    # 1. Delete slide
    if re.search(r"削除|\b(?:delete|remove)\s+slide\b", instruction, re.IGNORECASE):
        idx = _resolve_pptx_target_slide(instruction, len(slides))
        if idx is not None:
            if len(slides) <= 1:
                raise ArtifactGenError("INVALID_REQUEST", "cannot delete the only remaining slide")
            removed = slides.pop(idx)
            merged["slides"] = slides
            target_scope.append(f"slide:{idx + 1}")
            change_set.append(
                {"target": f"slide:{idx + 1}", "operation": "delete_slide", "before": removed.get("title"), "after": None}
            )
            return

    # 2. Add new slide
    if re.search(r"スライド(?:を)?追加|\b(?:add|append)\s+(?:a\s+)?(?:new\s+)?slide\b", instruction, re.IGNORECASE):
        new_title = _extract_title_change(instruction) or _extract_addition_text(instruction) or f"追加スライド {len(slides) + 1}"
        bullets: list[str] = []
        body_txt = _extract_body_replacement(instruction)
        if body_txt:
            bullets.append(body_txt)
        new_slide = {
            "slideNumber": len(slides) + 1,
            "layout": "title_content",
            "title": new_title,
            "bullets": bullets,
        }
        slides.append(new_slide)
        merged["slides"] = slides
        target_scope.append(f"slide:{len(slides)}")
        change_set.append(
            {"target": f"slide:{len(slides)}", "operation": "add_slide", "before": None, "after": new_title}
        )
        return

    # 3. Target a specific slide or deck-level title
    idx = _resolve_pptx_target_slide(instruction, len(slides))
    changed_here = False
    if idx is not None:
        slide = slides[idx]
        scope_id = f"slide:{idx + 1}"
        new_title = _extract_title_change(instruction)
        if new_title and new_title != slide.get("title"):
            before = slide.get("title")
            slide["title"] = new_title
            target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "update_slide_title", "before": before, "after": new_title})
            changed_here = True

        new_sub = _extract_subtitle_change(instruction)
        if new_sub and new_sub != slide.get("subtitle"):
            before = slide.get("subtitle")
            slide["subtitle"] = new_sub
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "update_slide_subtitle", "before": before, "after": new_sub})
            changed_here = True

        new_notes = _extract_notes_change(instruction)
        if new_notes and new_notes != slide.get("speakerNotes"):
            before = slide.get("speakerNotes")
            slide["speakerNotes"] = new_notes
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "update_speaker_notes", "before": before, "after": new_notes})
            changed_here = True

        rep = _extract_replace_pair(instruction)
        if rep is not None:
            old_s, new_s = rep
            if old_s in str(slide.get("title", "")):
                before = slide["title"]
                slide["title"] = str(slide["title"]).replace(old_s, new_s)
                if scope_id not in target_scope:
                    target_scope.append(scope_id)
                change_set.append({"target": scope_id, "operation": "replace_text", "before": before, "after": slide["title"]})
                changed_here = True
            new_bullets = []
            bullet_changed = False
            for b in list(slide.get("bullets") or []):
                if old_s in b:
                    new_bullets.append(b.replace(old_s, new_s))
                    bullet_changed = True
                else:
                    new_bullets.append(b)
            if bullet_changed:
                before = list(slide.get("bullets") or [])
                slide["bullets"] = new_bullets
                if scope_id not in target_scope:
                    target_scope.append(scope_id)
                change_set.append({"target": scope_id, "operation": "replace_bullet_text", "before": before, "after": new_bullets})
                changed_here = True

        body_rep = _extract_body_replacement(instruction)
        if body_rep and not changed_here:
            before = list(slide.get("bullets") or [])
            slide["bullets"] = [body_rep]
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "replace_bullets", "before": before, "after": [body_rep]})
            changed_here = True

        add_txt = _extract_addition_text(instruction)
        if add_txt and not new_title:
            bullets = list(slide.get("bullets") or [])
            bullets.append(add_txt)
            slide["bullets"] = bullets
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "add_bullet", "before": None, "after": add_txt})
            changed_here = True

        slides[idx] = slide
        merged["slides"] = slides
        return

    # Deck-level title or global replace if no specific slide targeted
    new_deck_title = _extract_title_change(instruction)
    if new_deck_title and new_deck_title != merged.get("title"):
        before = merged.get("title")
        merged["title"] = new_deck_title
        target_scope.append("title")
        change_set.append({"target": "title", "operation": "update_title", "before": before, "after": new_deck_title})
        return

    rep = _extract_replace_pair(instruction)
    if rep is not None:
        old_s, new_s = rep
        for s_idx, slide in enumerate(slides):
            s_changed = False
            if old_s in str(slide.get("title", "")):
                slide["title"] = str(slide["title"]).replace(old_s, new_s)
                s_changed = True
            new_bullets = [b.replace(old_s, new_s) if old_s in b else b for b in list(slide.get("bullets") or [])]
            if new_bullets != list(slide.get("bullets") or []):
                slide["bullets"] = new_bullets
                s_changed = True
            if s_changed:
                scope_id = f"slide:{s_idx + 1}"
                target_scope.append(scope_id)
                change_set.append({"target": scope_id, "operation": "replace_text", "before": old_s, "after": new_s})
        merged["slides"] = slides


def _docx_pdf_section_ranges(blocks: list[dict[str, Any]]) -> list[tuple[int, int, str]]:
    """Group DOCX/PDF blocks into logical sections keyed by headings (1-based index)."""
    heading_indices = [i for i, b in enumerate(blocks) if b.get("kind") == "heading"]
    if not heading_indices:
        return [(0, len(blocks), "section:1")]
    ranges: list[tuple[int, int, str]] = []
    for pos, h_idx in enumerate(heading_indices):
        end = heading_indices[pos + 1] if pos + 1 < len(heading_indices) else len(blocks)
        ranges.append((h_idx, end, str(blocks[h_idx].get("text") or f"section:{pos + 1}")))
    return ranges


def _apply_docx_or_pdf_patches(
    merged: dict[str, Any],
    patches: list[dict[str, Any]],
    target_scope: list[str],
    change_set: list[dict[str, Any]],
) -> None:
    blocks: list[dict[str, Any]] = list(merged.get("blocks", []))
    for patch in patches:
        sec_idx = patch.get("sectionIndex")
        blk_idx = patch.get("blockIndex")
        heading_match = patch.get("heading")
        delete_flag = bool(patch.get("delete", False))

        if blk_idx is not None:
            i = int(blk_idx) - 1
            if i < 0 or i >= len(blocks):
                raise ArtifactGenError("INVALID_REQUEST", f"blockIndex {blk_idx} out of range (1..{len(blocks)})")
            if delete_flag:
                if len(blocks) <= 1:
                    raise ArtifactGenError("INVALID_REQUEST", "cannot delete the only remaining block")
                removed = blocks.pop(i)
                target_scope.append(f"block:{blk_idx}")
                change_set.append({"target": f"block:{blk_idx}", "operation": "delete_block", "before": removed, "after": None})
            elif patch.get("text") is not None and blocks[i].get("kind") in {"heading", "paragraph"}:
                before = blocks[i].get("text")
                blocks[i]["text"] = str(patch["text"])
                target_scope.append(f"block:{blk_idx}")
                change_set.append({"target": f"block:{blk_idx}", "operation": "update_block_text", "before": before, "after": blocks[i]["text"]})
            continue

        ranges = _docx_pdf_section_ranges(blocks)
        chosen_pos: int | None = None
        if sec_idx is not None:
            pos = int(sec_idx) - 1
            if pos < 0 or pos >= len(ranges):
                raise ArtifactGenError("INVALID_REQUEST", f"sectionIndex {sec_idx} out of range (1..{len(ranges)})")
            chosen_pos = pos
        elif heading_match:
            for pos, (_s, _e, h_txt) in enumerate(ranges):
                if str(heading_match) in h_txt:
                    chosen_pos = pos
                    break
            if chosen_pos is None:
                raise ArtifactGenError("INVALID_REQUEST", f"section heading not found: {heading_match}")
        else:
            continue

        start, end, h_txt = ranges[chosen_pos]
        scope_id = f"section:{chosen_pos + 1}"
        if delete_flag:
            if end - start >= len(blocks):
                raise ArtifactGenError("INVALID_REQUEST", "cannot delete all document blocks")
            removed = blocks[start:end]
            del blocks[start:end]
            target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "delete_section", "before": h_txt, "after": None})
            continue

        if patch.get("newHeading") is not None and blocks[start].get("kind") == "heading":
            before = blocks[start].get("text")
            blocks[start]["text"] = str(patch["newHeading"])
            target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "update_heading", "before": before, "after": blocks[start]["text"]})

        if patch.get("paragraphs") is not None:
            new_paras = [{"kind": "paragraph", "text": str(t)} for t in list(patch["paragraphs"]) if str(t).strip()]
            keep_head = blocks[start : start + 1] if blocks[start].get("kind") == "heading" else []
            non_para = [b for b in blocks[start + len(keep_head) : end] if b.get("kind") != "paragraph"]
            before_count = sum(1 for b in blocks[start:end] if b.get("kind") == "paragraph")
            blocks[start:end] = [*keep_head, *new_paras, *non_para]
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "replace_paragraphs", "before": before_count, "after": len(new_paras)})
        elif patch.get("appendParagraphs") is not None:
            add_paras = [{"kind": "paragraph", "text": str(t)} for t in list(patch["appendParagraphs"]) if str(t).strip()]
            blocks[end:end] = add_paras
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "append_paragraphs", "before": None, "after": [p["text"] for p in add_paras]})
        elif patch.get("text") is not None:
            # Replace first paragraph in section, or insert one
            replaced = False
            for j in range(start, end):
                if blocks[j].get("kind") == "paragraph":
                    before = blocks[j].get("text")
                    blocks[j]["text"] = str(patch["text"])
                    replaced = True
                    if scope_id not in target_scope:
                        target_scope.append(scope_id)
                    change_set.append({"target": scope_id, "operation": "update_paragraph", "before": before, "after": blocks[j]["text"]})
                    break
            if not replaced:
                blocks.insert(end, {"kind": "paragraph", "text": str(patch["text"])})
                if scope_id not in target_scope:
                    target_scope.append(scope_id)
                change_set.append({"target": scope_id, "operation": "insert_paragraph", "before": None, "after": str(patch["text"])})
    merged["blocks"] = blocks


def _apply_html_patches(
    merged: dict[str, Any],
    patches: list[dict[str, Any]],
    target_scope: list[str],
    change_set: list[dict[str, Any]],
) -> None:
    sections: list[dict[str, Any]] = list(merged.get("sections", []))
    for patch in patches:
        sec_idx = patch.get("sectionIndex")
        heading_match = patch.get("heading")
        delete_flag = bool(patch.get("delete", False))
        chosen: int | None = None
        if sec_idx is not None:
            pos = int(sec_idx) - 1
            if pos < 0 or pos >= len(sections):
                raise ArtifactGenError("INVALID_REQUEST", f"sectionIndex {sec_idx} out of range (1..{len(sections)})")
            chosen = pos
        elif heading_match:
            for pos, s in enumerate(sections):
                if str(heading_match) in str(s.get("heading", "")):
                    chosen = pos
                    break
            if chosen is None:
                raise ArtifactGenError("INVALID_REQUEST", f"section heading not found: {heading_match}")
        else:
            continue

        scope_id = f"section:{chosen + 1}"
        if delete_flag:
            if len(sections) <= 1:
                raise ArtifactGenError("INVALID_REQUEST", "cannot delete the only remaining section")
            removed = sections.pop(chosen)
            target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "delete_section", "before": removed.get("heading"), "after": None})
            continue
        sec = sections[chosen]
        if patch.get("newHeading") is not None:
            before = sec.get("heading")
            sec["heading"] = str(patch["newHeading"])
            target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "update_heading", "before": before, "after": sec["heading"]})
        if patch.get("paragraphs") is not None:
            before = list(sec.get("paragraphs") or [])
            sec["paragraphs"] = [str(p) for p in list(patch["paragraphs"])]
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "replace_paragraphs", "before": before, "after": sec["paragraphs"]})
        elif patch.get("appendParagraphs") is not None:
            added = [str(p) for p in list(patch["appendParagraphs"])]
            sec["paragraphs"] = [*list(sec.get("paragraphs") or []), *added]
            if scope_id not in target_scope:
                target_scope.append(scope_id)
            change_set.append({"target": scope_id, "operation": "append_paragraphs", "before": None, "after": added})
    merged["sections"] = sections


def _apply_doc_or_html_instruction(
    fmt: ArtifactFormat,
    merged: dict[str, Any],
    instruction: str,
    target_scope: list[str],
    change_set: list[dict[str, Any]],
) -> None:
    # Section index detection
    sec_num: int | None = None
    for pat in (r"セクション\s*(\d+)", r"section\s*#?\s*(\d+)", r"(\d+)\s*ページ目", r"page\s*#?\s*(\d+)"):
        m = re.search(pat, instruction, re.IGNORECASE)
        if m:
            sec_num = int(m.group(1))
            break

    # Delete section
    if sec_num is not None and re.search(r"削除|\b(?:delete|remove)\b", instruction, re.IGNORECASE):
        if fmt == "html":
            _apply_html_patches(merged, [{"sectionIndex": sec_num, "delete": True}], target_scope, change_set)
        else:
            _apply_docx_or_pdf_patches(merged, [{"sectionIndex": sec_num, "delete": True}], target_scope, change_set)
        return

    # Add section
    if re.search(r"セクション(?:を)?追加|\b(?:add|append)\s+(?:a\s+)?(?:new\s+)?section\b", instruction, re.IGNORECASE):
        heading = _extract_title_change(instruction) or _extract_addition_text(instruction) or "追加セクション"
        body = _extract_body_replacement(instruction) or ""
        if fmt == "html":
            sections = list(merged.get("sections", []))
            sections.append({"heading": heading, "paragraphs": [body] if body else [heading]})
            merged["sections"] = sections
            scope_id = f"section:{len(sections)}"
        else:
            blocks = list(merged.get("blocks", []))
            blocks.append({"kind": "heading", "text": heading, "level": 1})
            if body:
                blocks.append({"kind": "paragraph", "text": body})
            merged["blocks"] = blocks
            scope_id = f"section:{len(_docx_pdf_section_ranges(blocks))}"
        target_scope.append(scope_id)
        change_set.append({"target": scope_id, "operation": "add_section", "before": None, "after": heading})
        return

    # Targeted section edit
    if sec_num is not None:
        patch: dict[str, Any] = {"sectionIndex": sec_num}
        new_heading_m = re.search(
            r"(?:見出し|タイトル)(?:を)?\s*[「『\"']([^」』\"']+)[」』\"']\s*(?:に変更|に更新)?|(?:rename|change)\s+(?:heading|title)\s+to\s+[\"']([^\"']+)[\"']",
            instruction,
            re.IGNORECASE,
        )
        if new_heading_m:
            patch["newHeading"] = (new_heading_m.group(1) or new_heading_m.group(2)).strip()
        body_rep = _extract_body_replacement(instruction)
        if body_rep:
            if fmt == "html":
                patch["paragraphs"] = [body_rep]
            else:
                patch["text"] = body_rep
        add_txt = _extract_addition_text(instruction)
        if add_txt and "newHeading" not in patch and "paragraphs" not in patch and "text" not in patch:
            patch["appendParagraphs"] = [add_txt]
        if len(patch) > 1:
            if fmt == "html":
                _apply_html_patches(merged, [patch], target_scope, change_set)
            else:
                _apply_docx_or_pdf_patches(merged, [patch], target_scope, change_set)
            return

    # Title update
    new_title = _extract_title_change(instruction)
    if new_title and new_title != merged.get("title"):
        before = merged.get("title")
        merged["title"] = new_title
        target_scope.append("title")
        change_set.append({"target": "title", "operation": "update_title", "before": before, "after": new_title})
        return

    # Global string replace
    rep = _extract_replace_pair(instruction)
    if rep is not None:
        old_s, new_s = rep
        if old_s in str(merged.get("title", "")):
            before = merged["title"]
            merged["title"] = str(merged["title"]).replace(old_s, new_s)
            target_scope.append("title")
            change_set.append({"target": "title", "operation": "replace_text", "before": before, "after": merged["title"]})
        if fmt == "html":
            for idx, sec in enumerate(merged.get("sections", [])):
                s_changed = False
                if old_s in str(sec.get("heading", "")):
                    sec["heading"] = str(sec["heading"]).replace(old_s, new_s)
                    s_changed = True
                new_ps = [p.replace(old_s, new_s) if old_s in p else p for p in list(sec.get("paragraphs") or [])]
                if new_ps != list(sec.get("paragraphs") or []):
                    sec["paragraphs"] = new_ps
                    s_changed = True
                if s_changed:
                    target_scope.append(f"section:{idx + 1}")
                    change_set.append({"target": f"section:{idx + 1}", "operation": "replace_text", "before": old_s, "after": new_s})
        else:
            for idx, blk in enumerate(merged.get("blocks", [])):
                if blk.get("kind") in {"heading", "paragraph"} and old_s in str(blk.get("text", "")):
                    blk["text"] = str(blk["text"]).replace(old_s, new_s)
                    target_scope.append(f"block:{idx + 1}")
                    change_set.append({"target": f"block:{idx + 1}", "operation": "replace_text", "before": old_s, "after": new_s})
        return

    # Append paragraph to document
    add_txt = _extract_addition_text(instruction)
    if add_txt:
        if fmt == "html":
            sections = list(merged.get("sections", []))
            if sections:
                sections[-1]["paragraphs"] = [*list(sections[-1].get("paragraphs") or []), add_txt]
                target_scope.append(f"section:{len(sections)}")
                change_set.append({"target": f"section:{len(sections)}", "operation": "append_paragraph", "before": None, "after": add_txt})
        else:
            blocks = list(merged.get("blocks", []))
            blocks.append({"kind": "paragraph", "text": add_txt})
            merged["blocks"] = blocks
            target_scope.append(f"block:{len(blocks)}")
            change_set.append({"target": f"block:{len(blocks)}", "operation": "append_paragraph", "before": None, "after": add_txt})


def _apply_xlsx_cell_update(
    sheets: list[dict[str, Any]],
    sheet_name: str,
    coord: str,
    value: Any,
    target_scope: list[str],
    change_set: list[dict[str, Any]],
) -> None:
    target_sheet = next((s for s in sheets if s.get("name") == sheet_name), None)
    if target_sheet is None:
        raise ArtifactGenError("INVALID_REQUEST", f"sheet not found: {sheet_name}")
    row_idx, col_idx = _parse_cell_coord(coord)
    rows: list[list[Any]] = list(target_sheet.get("rows", []))
    while len(rows) <= row_idx:
        rows.append([])
    while len(rows[row_idx]) <= col_idx:
        rows[row_idx].append(None)
    before = rows[row_idx][col_idx]
    rows[row_idx][col_idx] = value
    target_sheet["rows"] = rows
    scope_id = f"sheet:{sheet_name}!{coord.upper()}"
    target_scope.append(scope_id)
    change_set.append({"target": scope_id, "operation": "update_cell", "before": before, "after": value})


def _apply_xlsx_patches_and_instruction(
    merged: dict[str, Any],
    revision: RevisionRequestV1,
    target_scope: list[str],
    change_set: list[dict[str, Any]],
) -> None:
    sheets: list[dict[str, Any]] = list(merged.get("sheets", []))

    for patch in revision.sheetUpdates:
        name = str(patch.get("name") or "")
        delete_flag = bool(patch.get("delete", False))
        idx = next((i for i, s in enumerate(sheets) if s.get("name") == name), None)
        if idx is None:
            if patch.get("rows") is not None and not delete_flag:
                new_sheet = {"name": name, "rows": list(patch["rows"])}
                sheets.append(new_sheet)
                target_scope.append(f"sheet:{name}")
                change_set.append({"target": f"sheet:{name}", "operation": "add_sheet", "before": None, "after": name})
                continue
            raise ArtifactGenError("INVALID_REQUEST", f"sheet not found: {name}")
        if delete_flag:
            if len(sheets) <= 1:
                raise ArtifactGenError("INVALID_REQUEST", "cannot delete the only remaining sheet")
            sheets.pop(idx)
            target_scope.append(f"sheet:{name}")
            change_set.append({"target": f"sheet:{name}", "operation": "delete_sheet", "before": name, "after": None})
            continue
        if patch.get("newName"):
            before = sheets[idx]["name"]
            sheets[idx]["name"] = str(patch["newName"])
            target_scope.append(f"sheet:{before}")
            change_set.append({"target": f"sheet:{before}", "operation": "rename_sheet", "before": before, "after": sheets[idx]["name"]})
        if patch.get("rows") is not None:
            before_len = len(sheets[idx].get("rows", []))
            sheets[idx]["rows"] = list(patch["rows"])
            target_scope.append(f"sheet:{sheets[idx]['name']}")
            change_set.append({"target": f"sheet:{sheets[idx]['name']}", "operation": "replace_rows", "before": before_len, "after": len(sheets[idx]["rows"])})
        elif patch.get("appendRows") is not None:
            added = list(patch["appendRows"])
            sheets[idx]["rows"] = [*list(sheets[idx].get("rows", [])), *added]
            target_scope.append(f"sheet:{sheets[idx]['name']}")
            change_set.append({"target": f"sheet:{sheets[idx]['name']}", "operation": "append_rows", "before": None, "after": len(added)})

    for cell_patch in revision.cellUpdates:
        val = cell_patch.value.model_dump(mode="json") if hasattr(cell_patch.value, "model_dump") else cell_patch.value
        _apply_xlsx_cell_update(sheets, cell_patch.sheet, cell_patch.cell, val, target_scope, change_set)

    instruction = (revision.instruction or "").strip()
    if instruction:
        # Resolve optional target sheet name
        sheet_name: str | None = None
        for pat in (
            r"シート\s*[「『\"']([^」』\"']+)[」』\"']",
            r"シート\s*([^\s、。の!]+)",
            r"sheet\s+[\"']([^\"']+)[\"']",
            r"sheet\s+([A-Za-z0-9_\u3000-\u9FFF-]+)",
        ):
            m = re.search(pat, instruction, re.IGNORECASE)
            if m:
                cand = m.group(1).strip()
                if any(s.get("name") == cand for s in sheets):
                    sheet_name = cand
                    break
        default_sheet = sheet_name or (sheets[0]["name"] if sheets else "")

        # Cell update via instruction e.g. "B2を2500に変更", "set B2 to 2500", "セルC3を=SUM(B2:B3)に変更"
        cell_patterns = [
            r"(?:セル\s*)?([A-Z]{1,3}[1-9][0-9]{0,4})\s*(?:の値を|を)\s*[「『\"']?([^」』\"'\s、。]+)[」』\"']?\s*(?:に変更|に更新|に設定)",
            r"(?:set|update|change)\s+(?:cell\s+)?([A-Z]{1,3}[1-9][0-9]{0,4})\s+to\s+[\"']?([^\"'\n,;]+)[\"']?",
        ]
        matched_cell = False
        for pat in cell_patterns:
            for cm in re.finditer(pat, instruction, re.IGNORECASE):
                coord = cm.group(1).upper()
                parsed_val = _parse_scalar_cell_value(cm.group(2))
                _apply_xlsx_cell_update(sheets, default_sheet, coord, parsed_val, target_scope, change_set)
                matched_cell = True
            if matched_cell:
                break

        if not matched_cell:
            new_title = _extract_title_change(instruction)
            if new_title and new_title != merged.get("title"):
                before = merged.get("title")
                merged["title"] = new_title
                target_scope.append("title")
                change_set.append({"target": "title", "operation": "update_title", "before": before, "after": new_title})
            else:
                rep = _extract_replace_pair(instruction)
                if rep is not None:
                    old_s, new_s = rep
                    for s in sheets:
                        if sheet_name and s.get("name") != sheet_name:
                            continue
                        for r_idx, row in enumerate(s.get("rows", [])):
                            for c_idx, cell in enumerate(row):
                                if isinstance(cell, str) and old_s in cell:
                                    row[c_idx] = cell.replace(old_s, new_s)
                                    scope_id = f"sheet:{s['name']}!R{r_idx + 1}C{c_idx + 1}"
                                    target_scope.append(scope_id)
                                    change_set.append({"target": scope_id, "operation": "replace_cell_text", "before": old_s, "after": new_s})

    merged["sheets"] = sheets


def _compute_preserved_elements(
    fmt: ArtifactFormat,
    plan_dict: dict[str, Any],
    target_scope: list[str],
) -> list[str]:
    touched = set(target_scope)
    preserved: list[str] = []
    if fmt == "pptx":
        for i in range(1, len(plan_dict.get("slides", [])) + 1):
            key = f"slide:{i}"
            if key not in touched:
                preserved.append(key)
    elif fmt == "html":
        for i in range(1, len(plan_dict.get("sections", [])) + 1):
            key = f"section:{i}"
            if key not in touched:
                preserved.append(key)
    elif fmt in {"docx", "pdf"}:
        ranges = _docx_pdf_section_ranges(list(plan_dict.get("blocks", [])))
        for i in range(1, len(ranges) + 1):
            key = f"section:{i}"
            if key not in touched:
                preserved.append(key)
    elif fmt == "xlsx":
        for s in plan_dict.get("sheets", []):
            sname = str(s.get("name"))
            if not any(t == f"sheet:{sname}" or t.startswith(f"sheet:{sname}!") for t in touched):
                preserved.append(f"sheet:{sname}")
    return preserved


def plan_and_apply_revision(
    parent_format: ArtifactFormat,
    parent_plan_dict: dict[str, Any],
    revision: RevisionRequestV1,
    *,
    parent_artifact_id: str | None = None,
    parent_file_name: str | None = None,
) -> tuple[dict[str, Any], RevisionPlan]:
    """Plan and apply a structured or instruction-driven revision, rejecting silent no-ops and unsupported requests."""
    unsupported = _detect_unsupported_elements(revision.instruction)
    if unsupported:
        raise ArtifactGenError(
            "UNSUPPORTED_REVISION_ELEMENT",
            f"requested revision includes unsupported element(s): {', '.join(unsupported)}",
            http_status=422,
        )

    target_scope: list[str] = []
    change_set: list[dict[str, Any]] = []

    if revision.plan is not None:
        candidate = json_deepcopy_dict(revision.plan)
        candidate.setdefault("format", parent_format)
        validate_plan(parent_format, candidate)
        if canonical_json(candidate) == canonical_json(parent_plan_dict) and (
            revision.fileName is None or revision.fileName == parent_file_name
        ):
            raise ArtifactGenError(
                "REVISION_NO_EFFECTIVE_CHANGE",
                "revision plan produced zero effective changes compared to parent artifact",
                http_status=422,
            )
        target_scope.append("full_plan")
        change_set.append({"target": "full_plan", "operation": "replace_plan", "before": None, "after": "updated"})
        rev_plan = RevisionPlan(
            parent_artifact_id=parent_artifact_id,
            instruction=revision.instruction,
            target_scope=target_scope,
            change_set=change_set,
            preserved_elements=[],
            unsupported_elements=[],
            requires_regeneration=True,
        )
        return candidate, rev_plan

    if parent_format != "pptx" and revision.slideUpdates:
        raise ArtifactGenError("INVALID_REQUEST", "slideUpdates is only supported for pptx artifacts")
    if parent_format != "xlsx" and (revision.sheetUpdates or revision.cellUpdates):
        raise ArtifactGenError("INVALID_REQUEST", "sheetUpdates/cellUpdates are only supported for xlsx artifacts")
    if parent_format not in {"docx", "pdf", "html"} and (revision.sectionUpdates or revision.pageUpdates):
        raise ArtifactGenError("INVALID_REQUEST", "sectionUpdates/pageUpdates are only supported for docx, pdf, or html artifacts")

    merged = json_deepcopy_dict(parent_plan_dict)

    if revision.title is not None and revision.title != merged.get("title"):
        before = merged.get("title")
        merged["title"] = revision.title
        target_scope.append("title")
        change_set.append({"target": "title", "operation": "update_title", "before": before, "after": revision.title})

    if parent_format == "pptx":
        if revision.slideUpdates:
            slides = list(merged.get("slides", []))
            for patch in revision.slideUpdates:
                idx = patch.slideNumber - 1
                if idx < 0 or idx >= len(slides):
                    raise ArtifactGenError(
                        "INVALID_REQUEST",
                        f"slideNumber {patch.slideNumber} out of range (1..{len(slides)})",
                    )
                before_title = slides[idx].get("title")
                slide_dict = patch.slide.model_dump(mode="json")
                slide_dict["slideNumber"] = patch.slideNumber
                slides[idx] = slide_dict
                scope_id = f"slide:{patch.slideNumber}"
                target_scope.append(scope_id)
                change_set.append(
                    {"target": scope_id, "operation": "replace_slide", "before": before_title, "after": slide_dict.get("title")}
                )
            merged["slides"] = slides
        if revision.instruction and revision.instruction.strip():
            _apply_pptx_instruction(merged, revision.instruction.strip(), target_scope, change_set)

    elif parent_format in {"docx", "pdf"}:
        patches = [*list(revision.sectionUpdates), *list(revision.pageUpdates)]
        if patches:
            _apply_docx_or_pdf_patches(merged, patches, target_scope, change_set)
        if revision.instruction and revision.instruction.strip():
            _apply_doc_or_html_instruction(parent_format, merged, revision.instruction.strip(), target_scope, change_set)

    elif parent_format == "html":
        patches = [*list(revision.sectionUpdates), *list(revision.pageUpdates)]
        if patches:
            _apply_html_patches(merged, patches, target_scope, change_set)
        if revision.instruction and revision.instruction.strip():
            _apply_doc_or_html_instruction("html", merged, revision.instruction.strip(), target_scope, change_set)

    elif parent_format == "xlsx":
        _apply_xlsx_patches_and_instruction(merged, revision, target_scope, change_set)

    elif parent_format in {"png", "svg"} and revision.instruction and revision.instruction.strip():
        new_title = _extract_title_change(revision.instruction.strip())
        if new_title and new_title != merged.get("title"):
            before = merged.get("title")
            merged["title"] = new_title
            target_scope.append("title")
            change_set.append({"target": "title", "operation": "update_title", "before": before, "after": new_title})

    validate_plan(parent_format, merged)

    normalized_file_name = (
        sanitize_filename(revision.fileName, parent_format)
        if revision.fileName is not None
        else None
    )
    file_renamed = (
        normalized_file_name is not None
        and parent_file_name is not None
        and normalized_file_name != parent_file_name
    )
    if canonical_json(merged) == canonical_json(parent_plan_dict) and not file_renamed:
        raise ArtifactGenError(
            "REVISION_NO_EFFECTIVE_CHANGE",
            "revision request produced zero effective changes against parent plan; specify a concrete target or edit",
            http_status=422,
        )

    preserved = _compute_preserved_elements(parent_format, merged, target_scope)
    rev_plan = RevisionPlan(
        parent_artifact_id=parent_artifact_id,
        instruction=revision.instruction,
        target_scope=target_scope,
        change_set=change_set,
        preserved_elements=preserved,
        unsupported_elements=[],
        requires_regeneration=True,
    )
    return merged, rev_plan


def diff_plans(
    fmt: ArtifactFormat,
    base_plan: dict[str, Any],
    other_plan: dict[str, Any],
) -> dict[str, Any]:
    """Compute a structured format-aware diff between two artifact plans."""
    diff: dict[str, Any] = {
        "titleChanged": base_plan.get("title") != other_plan.get("title"),
        "baseTitle": base_plan.get("title"),
        "otherTitle": other_plan.get("title"),
        "changedElements": [],
        "addedElements": [],
        "removedElements": [],
    }
    if fmt == "pptx":
        base_slides = list(base_plan.get("slides", []))
        other_slides = list(other_plan.get("slides", []))
        shared = min(len(base_slides), len(other_slides))
        for i in range(shared):
            if canonical_json(base_slides[i]) != canonical_json(other_slides[i]):
                diff["changedElements"].append(f"slide:{i + 1}")
        for i in range(shared, len(other_slides)):
            diff["addedElements"].append(f"slide:{i + 1}")
        for i in range(shared, len(base_slides)):
            diff["removedElements"].append(f"slide:{i + 1}")
    elif fmt == "html":
        base_secs = list(base_plan.get("sections", []))
        other_secs = list(other_plan.get("sections", []))
        shared = min(len(base_secs), len(other_secs))
        for i in range(shared):
            if canonical_json(base_secs[i]) != canonical_json(other_secs[i]):
                diff["changedElements"].append(f"section:{i + 1}")
        for i in range(shared, len(other_secs)):
            diff["addedElements"].append(f"section:{i + 1}")
        for i in range(shared, len(base_secs)):
            diff["removedElements"].append(f"section:{i + 1}")
    elif fmt in {"docx", "pdf"}:
        base_blks = list(base_plan.get("blocks", []))
        other_blks = list(other_plan.get("blocks", []))
        shared = min(len(base_blks), len(other_blks))
        for i in range(shared):
            if canonical_json(base_blks[i]) != canonical_json(other_blks[i]):
                diff["changedElements"].append(f"block:{i + 1}")
        for i in range(shared, len(other_blks)):
            diff["addedElements"].append(f"block:{i + 1}")
        for i in range(shared, len(base_blks)):
            diff["removedElements"].append(f"block:{i + 1}")
    elif fmt == "xlsx":
        base_map = {str(s.get("name")): s for s in base_plan.get("sheets", [])}
        other_map = {str(s.get("name")): s for s in other_plan.get("sheets", [])}
        for name, other_sheet in other_map.items():
            if name not in base_map:
                diff["addedElements"].append(f"sheet:{name}")
            elif canonical_json(base_map[name]) != canonical_json(other_sheet):
                diff["changedElements"].append(f"sheet:{name}")
        for name in base_map:
            if name not in other_map:
                diff["removedElements"].append(f"sheet:{name}")
    return diff
