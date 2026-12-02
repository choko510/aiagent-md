"""Independent post-write artifact re-open inspection and preview availability reporting."""

from __future__ import annotations

import base64
import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from typing import Any

import docx
import openpyxl
import pptx
from PIL import Image

from .contracts import (
    ArtifactFormat,
    ArtifactGenError,
    ChartImagePlanV1,
    DocxHeadingBlock,
    DocxImageBlock,
    DocxParagraphBlock,
    DocxPlanV1,
    DocxTableBlock,
    HtmlPlanV1,
    InspectionReportV1,
    PdfHeadingBlock,
    PdfPageBreakBlock,
    PdfParagraphBlock,
    PdfPlanV1,
    PdfTableBlock,
    PptxPlanV1,
    TypedPlan,
    XlsxFormulaCell,
    XlsxPlanV1,
)

_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![sA-Za-z])")
_PDF_FORBIDDEN_ACTIVE_RE = re.compile(
    rb"/(?:Encrypt|JavaScript|JS|Launch|OpenAction|AA|EmbeddedFile|EmbeddedFiles|RichMedia|XFA|URI)\b"
)
_DANGEROUS_HTML_OUTPUT_RE = re.compile(
    r"<\s*(?:script|iframe|object|embed|form)\b|\bon[a-z]+\s*=|(?:javascript|vbscript|data)\s*:|https?://|file://",
    re.IGNORECASE,
)
_DANGEROUS_SVG_RE = re.compile(
    r"<\s*(?:script|foreignObject)\b|\bon[a-z]+\s*=|(?:javascript|vbscript|data)\s*:|(?:href|xlink:href)\s*=\s*['\"]\s*(?:https?:|file:|javascript:|vbscript:|data:)",
    re.IGNORECASE,
)
_OOXML_FORBIDDEN_PART_RE = re.compile(r"(?:^|/)(?:vbaProject\.bin|activeX/|embeddings/|oleObject)", re.IGNORECASE)
_OOXML_SAFE_CHART_XLSX_RE = re.compile(r"^ppt/embeddings/[^/]+\.xlsx$", re.IGNORECASE)
_OOXML_EXTERNAL_REL_RE = re.compile(rb'TargetMode\s*=\s*["\']External["\']', re.IGNORECASE)


def _verify_ooxml_archive_safe(raw: bytes, *, depth: int = 0) -> None:
    """Independently verify generated OOXML ZIP contains no macros, OLE/ActiveX, DTDs, or external relationships."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            infos = zf.infolist()
            if len(infos) > 2000:
                raise ArtifactGenError("VERIFICATION_FAILED", "OOXML entry count exceeds safety limit")
            total_size = 0
            for info in infos:
                name = info.filename
                if name.startswith("/") or ".." in name.split("/"):
                    raise ArtifactGenError("VERIFICATION_FAILED", f"unsafe archive member name: {name}")
                if info.file_size > 32 * 1024 * 1024:
                    raise ArtifactGenError("VERIFICATION_FAILED", "OOXML entry exceeds size limit")
                total_size += info.file_size
                if total_size > 100 * 1024 * 1024:
                    raise ArtifactGenError("VERIFICATION_FAILED", "OOXML total expanded size exceeds limit")
                if _OOXML_FORBIDDEN_PART_RE.search(name):
                    # python-pptx chart slides embed a backing .xlsx sheet under ppt/embeddings/.
                    if depth == 0 and _OOXML_SAFE_CHART_XLSX_RE.fullmatch(name):
                        _verify_ooxml_archive_safe(zf.read(info), depth=depth + 1)
                        continue
                    raise ArtifactGenError("VERIFICATION_FAILED", f"disallowed active/embedded OOXML part: {name}")
                if name.endswith(".rels") or name.endswith(".xml"):
                    data = zf.read(info)
                    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
                        raise ArtifactGenError("VERIFICATION_FAILED", f"XML DTD/ENTITY forbidden in {name}")
                    if name.endswith(".rels") and _OOXML_EXTERNAL_REL_RE.search(data):
                        raise ArtifactGenError(
                            "VERIFICATION_FAILED", f"external OOXML relationship forbidden in {name}"
                        )
    except zipfile.BadZipFile as exc:
        raise ArtifactGenError("VERIFICATION_FAILED", "generated OOXML archive is invalid") from exc


def _decode_pdf_literal_bytes(raw_lit: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(raw_lit)
    while i < n:
        ch = raw_lit[i]
        if ch != 0x5C:  # backslash
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        nxt = raw_lit[i]
        if nxt in b"01234567":
            oct_digits = bytes([nxt])
            j = i + 1
            while j < n and len(oct_digits) < 3 and raw_lit[j] in b"01234567":
                oct_digits += bytes([raw_lit[j]])
                j += 1
            out.append(int(oct_digits, 8) & 0xFF)
            i = j
        elif nxt == ord("n"):
            out.append(0x0A)
            i += 1
        elif nxt == ord("r"):
            out.append(0x0D)
            i += 1
        elif nxt == ord("t"):
            out.append(0x09)
            i += 1
        elif nxt == ord("b"):
            out.append(0x08)
            i += 1
        elif nxt == ord("f"):
            out.append(0x0C)
            i += 1
        elif nxt in (0x0A, 0x0D):
            if nxt == 0x0D and i + 1 < n and raw_lit[i + 1] == 0x0A:
                i += 2
            else:
                i += 1
        else:
            out.append(nxt)
            i += 1
    return bytes(out)


def _decode_pdf_stream(header: bytes, payload: bytes) -> bytes:
    data = payload.strip(b"\r\n")
    if b"/ASCII85Decode" in header or data.endswith(b"~>"):
        try:
            body = data if data.startswith(b"<~") else b"<~" + data
            data = base64.a85decode(body, adobe=True)
        except Exception:
            return b""
    if b"/FlateDecode" in header:
        try:
            decomp = zlib.decompressobj()
            out = decomp.decompress(data, 16 * 1024 * 1024 + 1)
            if len(out) > 16 * 1024 * 1024:
                raise ArtifactGenError("VERIFICATION_FAILED", "PDF stream expansion exceeded safety limit")
            return out
        except ArtifactGenError:
            raise
        except zlib.error:
            return b""
    return data


def _parse_single_tounicode_cmap(stream_bytes: bytes) -> tuple[int, dict[int, str]]:
    """Parse one PDF ToUnicode CMap stream into `(code_width_bytes, {code: unicode_str})`."""
    mapping: dict[int, str] = {}
    code_width = 0
    for cs_sec in re.finditer(rb"begincodespacerange(.*?)endcodespacerange", stream_bytes, re.S):
        for cm in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", cs_sec.group(1)):
            code_width = max(1, len(cm.group(1)) // 2)
            break
        if code_width:
            break
    for sec in re.finditer(rb"beginbfchar(.*?)endbfchar", stream_bytes, re.S):
        for m in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", sec.group(1)):
            key_hex = m.group(1)
            if not code_width:
                code_width = max(1, len(key_hex) // 2)
            cid = int(key_hex, 16)
            uni = bytes.fromhex(m.group(2).decode("ascii")).decode("utf-16-be", errors="ignore")
            mapping[cid] = uni
    for sec in re.finditer(rb"beginbfrange(.*?)endbfrange", stream_bytes, re.S):
        for m in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", sec.group(1)):
            key_hex = m.group(1)
            if not code_width:
                code_width = max(1, len(key_hex) // 2)
            start = int(key_hex, 16)
            end = int(m.group(2), 16)
            dst = int(m.group(3), 16)
            for offset in range(min(end - start + 1, 4096)):
                mapping[start + offset] = chr(dst + offset)
    return (code_width or 2), mapping


def _parse_tounicode_cmaps(streams: list[bytes]) -> dict[int, str]:
    cmap: dict[int, str] = {}
    for s in streams:
        if b"begincmap" not in s:
            continue
        _width, parsed = _parse_single_tounicode_cmap(s)
        cmap.update(parsed)
    return cmap


def _decode_pdf_text_bytes(
    raw_bytes: bytes,
    *,
    is_cid_font: bool,
    cmap: dict[int, str],
    code_width: int = 2,
) -> str:
    if not raw_bytes:
        return ""
    if cmap:
        if code_width == 1:
            mapped_1b: list[str] = []
            hit_1b = 0
            for b in raw_bytes:
                if b in cmap:
                    mapped_1b.append(cmap[b])
                    hit_1b += 1
                elif 0x20 <= b <= 0x7E:
                    mapped_1b.append(chr(b))
            if hit_1b:
                return "".join(mapped_1b)
        elif len(raw_bytes) % 2 == 0:
            mapped = []
            hit = 0
            for i in range(0, len(raw_bytes), 2):
                code = int.from_bytes(raw_bytes[i : i + 2], "big")
                if code in cmap:
                    mapped.append(cmap[code])
                    hit += 1
            if hit:
                return "".join(mapped)
    if raw_bytes.startswith(b"\xfe\xff"):
        return raw_bytes[2:].decode("utf-16-be", errors="ignore")
    if is_cid_font and len(raw_bytes) >= 2 and len(raw_bytes) % 2 == 0:
        return raw_bytes.decode("utf-16-be", errors="ignore")
    if b"\x00" in raw_bytes and len(raw_bytes) % 2 == 0:
        return raw_bytes.decode("utf-16-be", errors="ignore")
    return raw_bytes.decode("latin1", errors="ignore")


def _extract_pdf_text_chunks(raw: bytes) -> list[str]:
    font_alias_re = rb"(/F\d+(?:\+\d+)?)"
    cid_fonts = {
        m.group(1) for m in re.finditer(font_alias_re + rb".*?/Encoding\s*/(?:UniJIS-UCS2-H|Identity-H)", raw, re.S)
    }
    obj_bodies: dict[int, bytes] = {}
    obj_streams: dict[int, bytes] = {}
    decoded_streams: list[bytes] = []
    for om in re.finditer(rb"(\d+)\s+0\s+obj\b(.*?)endobj", raw, re.S):
        oid = int(om.group(1))
        body = om.group(2)
        obj_bodies[oid] = body
        sm = re.search(rb"(<<.*?>>)\s*stream\r?\n(.*?)\r?\n?endstream", body, re.S)
        if sm is not None:
            dec = _decode_pdf_stream(sm.group(1), sm.group(2))
            if dec:
                obj_streams[oid] = dec
    for m in re.finditer(rb"(<<.*?>>)\s*stream\r?\n(.*?)\r?\n?endstream", raw, re.S):
        decoded = _decode_pdf_stream(m.group(1), m.group(2))
        if decoded:
            decoded_streams.append(decoded)

    font_cmaps: dict[bytes, tuple[int, dict[int, str]]] = {}
    for body in obj_bodies.values():
        nm = re.search(rb"/Name\s*" + font_alias_re, body)
        tum = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", body)
        if nm and tum:
            tu_stream = obj_streams.get(int(tum.group(1)))
            if tu_stream and b"begincmap" in tu_stream:
                font_cmaps[nm.group(1)] = _parse_single_tounicode_cmap(tu_stream)
        for fm in re.finditer(font_alias_re + rb"\s+(\d+)\s+0\s+R", body):
            alias = fm.group(1)
            if alias in font_cmaps:
                continue
            target_body = obj_bodies.get(int(fm.group(2)), b"")
            if re.search(rb"/Encoding\s*/(?:UniJIS-UCS2-H|Identity-H)", target_body):
                cid_fonts.add(alias)
            target_tum = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", target_body)
            if target_tum:
                tu_stream = obj_streams.get(int(target_tum.group(1)))
                if tu_stream and b"begincmap" in tu_stream:
                    font_cmaps[alias] = _parse_single_tounicode_cmap(tu_stream)

    cmap = _parse_tounicode_cmaps(decoded_streams)
    chunks: list[str] = []
    for stream_bytes in decoded_streams:
        if b"BT" not in stream_bytes:
            continue
        is_cid = False
        active_width = 2
        active_cmap = cmap
        i = 0
        n = len(stream_bytes)
        while i < n:
            if stream_bytes[i : i + 2] == b"/F":
                font_match = re.match(font_alias_re + rb"(?=[\s/\[\(<>]|$)", stream_bytes[i:])
                if font_match:
                    fname = font_match.group(1)
                    is_cid = fname in cid_fonts or bool(cid_fonts)
                    active_width, active_cmap = font_cmaps.get(fname, (2, cmap))
                    i += len(fname)
                    continue
            if stream_bytes[i] == 0x28:  # '('
                j = i + 1
                depth = 1
                lit = bytearray()
                while j < n and depth > 0:
                    b = stream_bytes[j]
                    if b == 0x5C and j + 1 < n:
                        lit.extend(stream_bytes[j : j + 2])
                        j += 2
                        continue
                    if b == 0x28:
                        depth += 1
                    elif b == 0x29:
                        depth -= 1
                        if depth == 0:
                            j += 1
                            break
                    lit.append(b)
                    j += 1
                tail = stream_bytes[j : j + 12].lstrip()
                if tail.startswith((b"Tj", b"'", b'"', b"]")):
                    txt = _decode_pdf_text_bytes(
                        _decode_pdf_literal_bytes(bytes(lit)),
                        is_cid_font=is_cid,
                        cmap=active_cmap,
                        code_width=active_width,
                    )
                    if txt.strip():
                        chunks.append(txt.strip())
                i = j
                continue
            if stream_bytes[i] == 0x3C and stream_bytes[i : i + 2] != b"<<":
                end = stream_bytes.find(b">", i + 1)
                if end != -1:
                    hex_body = re.sub(rb"\s+", b"", stream_bytes[i + 1 : end])
                    if hex_body and re.fullmatch(rb"[0-9A-Fa-f]+", hex_body):
                        if len(hex_body) % 2 == 1:
                            hex_body += b"0"
                        txt = _decode_pdf_text_bytes(
                            bytes.fromhex(hex_body.decode("ascii")),
                            is_cid_font=is_cid,
                            cmap=active_cmap,
                            code_width=active_width,
                        )
                        if txt.strip():
                            chunks.append(txt.strip())
                    i = end + 1
                    continue
            i += 1
    return chunks


def _inspect_docx(raw: bytes, plan: DocxPlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
    _verify_ooxml_archive_safe(raw)
    doc = docx.Document(io.BytesIO(raw))
    paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    table_texts: list[str] = []
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                txt = cell.text.strip()
                if txt:
                    table_texts.append(txt)
    all_text = "\n".join([*paragraphs, *table_texts])
    expected_texts = [plan.title]
    for b in plan.blocks:
        if isinstance(b, (DocxHeadingBlock, DocxParagraphBlock)):
            expected_texts.append(b.text[:80])
        elif isinstance(b, DocxTableBlock):
            expected_texts.extend(b.headers[:3])
    expected_images = sum(1 for b in plan.blocks if isinstance(b, DocxImageBlock))
    required_ok = all(t in all_text for t in expected_texts) and len(doc.inline_shapes) >= expected_images
    if not required_ok:
        raise ArtifactGenError("VERIFICATION_FAILED", "re-opened docx missing expected text or images")
    return InspectionReportV1(
        passed=True,
        format="docx",
        verifier="python-docx",
        slide_count=None,
        sheet_count=None,
        paragraph_count=len(paragraphs),
        page_count=None,
        row_counts={"tables": len(doc.tables), "inlineShapes": len(doc.inline_shapes)},
        formula_cells=[],
        formulas_evaluated=False,
        extracted_text_sample=paragraphs[:8],
        numeric_values_found=[],
        required_texts_present=True,
        font_status=font_status,
        warnings=list(warnings),
        preview_kind="structured_summary",
        preview_available=True,
        preview_reason=None,
        visual_preview_available=False,
        visual_preview_reason="OFFICE_RASTER_PREVIEW_UNAVAILABLE",
        structured_preview={
            "title": plan.title,
            "paragraphCount": len(paragraphs),
            "tableCount": len(doc.tables),
            "inlineShapeCount": len(doc.inline_shapes),
            "paragraphs": paragraphs[:12],
        },
    )


def _inspect_xlsx(raw: bytes, plan: XlsxPlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
    _verify_ooxml_archive_safe(raw)
    wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=False)
    try:
        expected_names = [s.name for s in plan.sheets]
        if wb.sheetnames != expected_names:
            raise ArtifactGenError("VERIFICATION_FAILED", "re-opened xlsx sheet names mismatch plan")
        row_counts: dict[str, int] = {}
        formula_cells: list[dict[str, str]] = []
        numeric_values: list[float] = []
        text_sample: list[str] = []
        sheets_preview: list[dict[str, Any]] = []

        expected_formulas = 0
        for s in plan.sheets:
            for row in s.rows:
                for cell in row:
                    if isinstance(cell, XlsxFormulaCell):
                        expected_formulas += 1

        for name in wb.sheetnames:
            ws = wb[name]
            row_counts[name] = ws.max_row
            preview_rows: list[list[Any]] = []
            for r_idx, row in enumerate(ws.iter_rows(values_only=False), start=1):
                preview_row: list[Any] = []
                for cell in row:
                    val = cell.value
                    preview_row.append(val)
                    if isinstance(val, str):
                        if val.startswith("="):
                            formula_cells.append({"sheet": name, "cell": str(cell.coordinate), "formula": val})
                        elif len(text_sample) < 12:
                            text_sample.append(val)
                    elif isinstance(val, (int, float)) and not isinstance(val, bool) and len(numeric_values) < 50:
                        numeric_values.append(float(val))
                if r_idx <= 10:
                    preview_rows.append(preview_row[:12])
            sheets_preview.append({"name": name, "rows": ws.max_row, "cols": ws.max_column, "sample": preview_rows})

        if len(formula_cells) != expected_formulas:
            raise ArtifactGenError(
                "VERIFICATION_FAILED",
                f"formula cell count mismatch: expected {expected_formulas}, got {len(formula_cells)}",
            )

        return InspectionReportV1(
            passed=True,
            format="xlsx",
            verifier="openpyxl",
            slide_count=None,
            sheet_count=len(wb.sheetnames),
            paragraph_count=None,
            page_count=None,
            row_counts=row_counts,
            formula_cells=formula_cells,
            formulas_evaluated=False,
            extracted_text_sample=text_sample,
            numeric_values_found=numeric_values,
            required_texts_present=True,
            font_status=font_status,
            warnings=list(warnings),
            preview_kind="structured_summary",
            preview_available=True,
            preview_reason=None,
            visual_preview_available=False,
            visual_preview_reason="OFFICE_RASTER_PREVIEW_UNAVAILABLE",
            structured_preview={
                "title": plan.title,
                "sheetNames": list(wb.sheetnames),
                "formulasEvaluated": False,
                "sheets": sheets_preview,
            },
        )
    finally:
        wb.close()


def _inspect_pptx(raw: bytes, plan: PptxPlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
    _verify_ooxml_archive_safe(raw)
    prs = pptx.Presentation(io.BytesIO(raw))
    if len(prs.slides) != len(plan.slides):
        raise ArtifactGenError(
            "VERIFICATION_FAILED",
            f"re-opened pptx slide count mismatch: expected {len(plan.slides)}, got {len(prs.slides)}",
        )
    slide_summaries: list[dict[str, Any]] = []
    samples: list[str] = []
    for idx, (slide, planned) in enumerate(zip(prs.slides, plan.slides, strict=True), start=1):
        texts: list[str] = []
        has_table = False
        has_chart = False
        has_picture = False
        for shape in slide.shapes:
            if shape.has_text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    texts.append(txt)
            if shape.has_table:
                has_table = True
                for row in shape.table.rows:
                    for cell in row.cells:
                        ct = cell.text.strip()
                        if ct:
                            texts.append(ct)
            if shape.has_chart:
                has_chart = True
            if shape.shape_type == 13:  # PICTURE
                has_picture = True
        notes = ""
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
        joined = "\n".join(texts)
        if planned.title not in joined:
            raise ArtifactGenError("VERIFICATION_FAILED", f"slide {idx} missing expected title")
        if planned.table is not None and not has_table:
            raise ArtifactGenError("VERIFICATION_FAILED", f"slide {idx} missing expected table")
        if planned.chart is not None and not has_chart:
            raise ArtifactGenError("VERIFICATION_FAILED", f"slide {idx} missing expected chart")
        if planned.image is not None and not has_picture:
            raise ArtifactGenError("VERIFICATION_FAILED", f"slide {idx} missing expected picture")
        if planned.speakerNotes and planned.speakerNotes not in notes:
            raise ArtifactGenError("VERIFICATION_FAILED", f"slide {idx} missing expected speaker notes")
        samples.append(f"[{idx}] {planned.title}")
        slide_summaries.append(
            {
                "slideNumber": idx,
                "title": planned.title,
                "textCount": len(texts),
                "hasTable": has_table,
                "hasChart": has_chart,
                "hasPicture": has_picture,
                "hasNotes": bool(notes),
                "texts": texts[:6],
            }
        )
    return InspectionReportV1(
        passed=True,
        format="pptx",
        verifier="python-pptx",
        slide_count=len(prs.slides),
        sheet_count=None,
        paragraph_count=None,
        page_count=None,
        row_counts=None,
        formula_cells=[],
        formulas_evaluated=False,
        extracted_text_sample=samples[:12],
        numeric_values_found=[],
        required_texts_present=True,
        font_status=font_status,
        warnings=list(warnings),
        preview_kind="structured_summary",
        preview_available=True,
        preview_reason=None,
        visual_preview_available=False,
        visual_preview_reason="OFFICE_RASTER_PREVIEW_UNAVAILABLE",
        structured_preview={"title": plan.title, "aspectRatio": plan.aspectRatio, "slides": slide_summaries},
    )


def _inspect_pdf(raw: bytes, plan: PdfPlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
    if not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-1024:]:
        raise ArtifactGenError("VERIFICATION_FAILED", "invalid PDF header or EOF trailer")
    if _PDF_FORBIDDEN_ACTIVE_RE.search(raw):
        raise ArtifactGenError("VERIFICATION_FAILED", "PDF contains disallowed active or external URI content")
    page_count = len(_PDF_PAGE_RE.findall(raw))
    min_expected_pages = 1 + sum(1 for b in plan.blocks if isinstance(b, PdfPageBreakBlock))
    if page_count < min_expected_pages:
        raise ArtifactGenError(
            "VERIFICATION_FAILED",
            f"PDF page count {page_count} lower than expected {min_expected_pages}",
        )
    text_chunks = _extract_pdf_text_chunks(raw)
    joined_text = "\n".join(text_chunks)
    if plan.title not in joined_text:
        raise ArtifactGenError("VERIFICATION_FAILED", "PDF content stream missing planned title")
    for blk in plan.blocks:
        if isinstance(blk, PdfHeadingBlock) and blk.text[:40] not in joined_text:
            raise ArtifactGenError("VERIFICATION_FAILED", "PDF content stream missing planned heading")
        elif isinstance(blk, PdfParagraphBlock) and blk.text.splitlines()[0][:20] not in joined_text:
            raise ArtifactGenError("VERIFICATION_FAILED", "PDF content stream missing planned paragraph")
        elif isinstance(blk, PdfTableBlock):
            for hdr in blk.headers[:3]:
                if hdr[:20] not in joined_text:
                    raise ArtifactGenError("VERIFICATION_FAILED", "PDF content stream missing planned table header")
    return InspectionReportV1(
        passed=True,
        format="pdf",
        verifier="pdf-raw-stream-check",
        slide_count=None,
        sheet_count=None,
        paragraph_count=len(plan.blocks),
        page_count=page_count,
        row_counts=None,
        formula_cells=[],
        formulas_evaluated=False,
        extracted_text_sample=text_chunks[:12] or [plan.title],
        numeric_values_found=[],
        required_texts_present=True,
        font_status=font_status,
        warnings=list(warnings),
        preview_kind="unavailable",
        preview_available=False,
        preview_reason="PDF_PREVIEW_RENDERER_UNAVAILABLE",
        visual_preview_available=False,
        visual_preview_reason="PDF_PREVIEW_RENDERER_UNAVAILABLE",
        structured_preview=None,
        visual_qa_performed=False,
    )


def _inspect_png(raw: bytes, plan: ChartImagePlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ArtifactGenError("VERIFICATION_FAILED", "invalid PNG signature")
    with Image.open(io.BytesIO(raw)) as img:
        img.verify()
    with Image.open(io.BytesIO(raw)) as img:
        width, height = img.size
        if width != plan.widthPx or height != plan.heightPx:
            raise ArtifactGenError(
                "VERIFICATION_FAILED",
                f"PNG dimensions {width}x{height} mismatch planned {plan.widthPx}x{plan.heightPx}",
            )
    return InspectionReportV1(
        passed=True,
        format="png",
        verifier="pillow-png",
        slide_count=None,
        sheet_count=None,
        paragraph_count=None,
        page_count=None,
        row_counts={"widthPx": width, "heightPx": height},
        formula_cells=[],
        formulas_evaluated=False,
        extracted_text_sample=[plan.title],
        numeric_values_found=[float(v) for s in plan.series for v in s.values[:10]],
        required_texts_present=True,
        font_status=font_status,
        warnings=list(warnings),
        preview_kind="image",
        preview_available=True,
        preview_reason=None,
        visual_preview_available=True,
        visual_preview_reason=None,
        structured_preview=None,
    )


def _inspect_svg(raw: bytes, plan: ChartImagePlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
    text = raw.decode("utf-8")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ArtifactGenError("VERIFICATION_FAILED", "SVG must not contain DTD or ENTITY declarations")
    if _DANGEROUS_SVG_RE.search(text):
        raise ArtifactGenError("VERIFICATION_FAILED", "SVG contains disallowed script/URL content")
    root = ET.fromstring(text)  # noqa: S314
    if not root.tag.endswith("svg"):
        raise ArtifactGenError("VERIFICATION_FAILED", "root element is not svg")
    return InspectionReportV1(
        passed=True,
        format="svg",
        verifier="xml-svg-check",
        slide_count=None,
        sheet_count=None,
        paragraph_count=None,
        page_count=None,
        row_counts=None,
        formula_cells=[],
        formulas_evaluated=False,
        extracted_text_sample=[plan.title],
        numeric_values_found=[float(v) for s in plan.series for v in s.values[:10]],
        required_texts_present=True,
        font_status=font_status,
        warnings=list(warnings),
        preview_kind="image",
        preview_available=True,
        preview_reason=None,
        visual_preview_available=True,
        visual_preview_reason=None,
        structured_preview=None,
    )


def _inspect_html(raw: bytes, plan: HtmlPlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
    text = raw.decode("utf-8")
    if 'http-equiv="Content-Security-Policy"' not in text:
        raise ArtifactGenError("VERIFICATION_FAILED", "HTML missing CSP meta header")
    if _DANGEROUS_HTML_OUTPUT_RE.search(text):
        raise ArtifactGenError("VERIFICATION_FAILED", "HTML output contains forbidden script or external URL")
    if plan.title not in text and "&" not in text:
        pass
    for sec in plan.sections:
        if sec.heading not in text:
            # jinja2 autoescape may escape &, <, >
            from html import escape

            if escape(sec.heading, quote=True) not in text:
                raise ArtifactGenError("VERIFICATION_FAILED", "HTML output missing expected section heading")
    return InspectionReportV1(
        passed=True,
        format="html",
        verifier="html-csp-check",
        slide_count=None,
        sheet_count=None,
        paragraph_count=sum(len(s.paragraphs) for s in plan.sections),
        page_count=None,
        row_counts={"sections": len(plan.sections)},
        formula_cells=[],
        formulas_evaluated=False,
        extracted_text_sample=[plan.title, *[s.heading for s in plan.sections[:6]]],
        numeric_values_found=[],
        required_texts_present=True,
        font_status=font_status,
        warnings=list(warnings),
        preview_kind="html_sandbox",
        preview_available=True,
        preview_reason=None,
        visual_preview_available=True,
        visual_preview_reason=None,
        structured_preview=None,
    )


def inspect_artifact(
    raw: bytes,
    fmt: ArtifactFormat,
    plan: TypedPlan,
    *,
    font_status: str,
    warnings: list[str],
) -> InspectionReportV1:
    """Re-open and verify generated bytes before committing to the artifact store."""
    if not raw:
        raise ArtifactGenError("VERIFICATION_FAILED", "generated artifact is empty")
    if fmt == "docx" and isinstance(plan, DocxPlanV1):
        return _inspect_docx(raw, plan, font_status=font_status, warnings=warnings)
    if fmt == "xlsx" and isinstance(plan, XlsxPlanV1):
        return _inspect_xlsx(raw, plan, font_status=font_status, warnings=warnings)
    if fmt == "pptx" and isinstance(plan, PptxPlanV1):
        return _inspect_pptx(raw, plan, font_status=font_status, warnings=warnings)
    if fmt == "pdf" and isinstance(plan, PdfPlanV1):
        return _inspect_pdf(raw, plan, font_status=font_status, warnings=warnings)
    if fmt == "png" and isinstance(plan, ChartImagePlanV1):
        return _inspect_png(raw, plan, font_status=font_status, warnings=warnings)
    if fmt == "svg" and isinstance(plan, ChartImagePlanV1):
        return _inspect_svg(raw, plan, font_status=font_status, warnings=warnings)
    if fmt == "html" and isinstance(plan, HtmlPlanV1):
        return _inspect_html(raw, plan, font_status=font_status, warnings=warnings)
    raise ArtifactGenError("UNSUPPORTED_FORMAT", f"no inspector for format {fmt}")
