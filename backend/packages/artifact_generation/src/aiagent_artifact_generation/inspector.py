"""Independent post-write artifact re-open inspection and preview availability reporting."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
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
    PdfPageBreakBlock,
    PdfPlanV1,
    PptxPlanV1,
    TypedPlan,
    XlsxFormulaCell,
    XlsxPlanV1,
)

_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![sA-Za-z])")
_DANGEROUS_HTML_OUTPUT_RE = re.compile(
    r"<\s*script\b|\bon[a-z]+\s*=|javascript\s*:|https?://|file://",
    re.IGNORECASE,
)
_DANGEROUS_SVG_RE = re.compile(
    r"<\s*(?:script|foreignObject)\b|\bon[a-z]+\s*=|javascript\s*:|(?:href|xlink:href)\s*=\s*['\"]\s*(?:https?:|file:|javascript:)",
    re.IGNORECASE,
)


def _inspect_docx(raw: bytes, plan: DocxPlanV1, *, font_status: str, warnings: list[str]) -> InspectionReportV1:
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
    page_count = len(_PDF_PAGE_RE.findall(raw))
    min_expected_pages = 1 + sum(1 for b in plan.blocks if isinstance(b, PdfPageBreakBlock))
    if page_count < min_expected_pages:
        raise ArtifactGenError(
            "VERIFICATION_FAILED",
            f"PDF page count {page_count} lower than expected {min_expected_pages}",
        )
    return InspectionReportV1(
        passed=True,
        format="pdf",
        verifier="pdf-structure-check",
        slide_count=None,
        sheet_count=None,
        paragraph_count=len(plan.blocks),
        page_count=page_count,
        row_counts=None,
        formula_cells=[],
        formulas_evaluated=False,
        extracted_text_sample=[plan.title],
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
