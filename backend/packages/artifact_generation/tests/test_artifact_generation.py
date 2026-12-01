"""Real generation, re-open inspection, versioning, and negative security tests for AI-02."""

from __future__ import annotations

import io
import sys
import threading
from pathlib import Path

import docx
import openpyxl
import pptx
import pytest
from aiagent_artifact_generation.contracts import (
    ArtifactGenError,
    GenerationLimits,
    GenerationRequestV1,
    PptxSlidePatchV1,
    PptxSlideSpec,
    RevisionRequestV1,
    artgen_availability_decision,
)
from aiagent_artifact_generation.service import ArtifactGenerationService
from aiagent_artifact_generation.store import (
    ArtifactGenBlobStore,
    InMemoryAdmittedImageResolver,
    InMemoryArtifactGenStore,
    Principal,
)
from aiagent_artifact_generation.worker import SubprocessArtifactWorker
from aiagent_domain import uuid7
from PIL import Image


def _make_service(
    tmp_path: Path,
    *,
    limits: GenerationLimits | None = None,
    worker: SubprocessArtifactWorker | None = None,
) -> tuple[ArtifactGenerationService, InMemoryArtifactGenStore, InMemoryAdmittedImageResolver]:
    key = bytes.fromhex("11" * 32)
    blobs = ArtifactGenBlobStore(
        tmp_path / "blobs",
        max_file_bytes=(limits or GenerationLimits()).max_output_bytes,
        encryption_keys={"k1": key},
        active_key_id="k1",
        require_encryption=True,
    )
    store = InMemoryArtifactGenStore()
    resolver = InMemoryAdmittedImageResolver()
    svc = ArtifactGenerationService(
        store=store,
        blobs=blobs,
        worker=worker or SubprocessArtifactWorker(),
        image_resolver=resolver,
        limits=limits,
    )
    return svc, store, resolver


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 48), color=(40, 110, 200))
    img.save(buf, format="PNG")
    return buf.getvalue()


def _principal(suffix: str) -> Principal:
    return Principal(
        tenant_id=f"01940000-0000-7000-8000-00000000000{suffix}",
        owner_user_id=f"01940000-0000-7000-8000-00000000010{suffix}",
        workspace_id=f"01940000-0000-7000-8000-00000000020{suffix}",
    )


def test_generate_and_reopen_japanese_docx_with_admitted_image(tmp_path: Path) -> None:
    svc, _, resolver = _make_service(tmp_path)
    owner = _principal("1")
    img_id = str(uuid7())
    resolver.register(owner, img_id, _make_png_bytes())

    req = GenerationRequestV1(
        format="docx",
        fileName="月次報告書.docx",
        plan={
            "title": "AI基盤 月次報告書",
            "subtitle": "2026年11月期",
            "language": "ja",
            "blocks": [
                {"kind": "heading", "text": "1. 実施概要", "level": 1},
                {"kind": "paragraph", "text": "日本語フォント設定と表組みの検証を実施しました。"},
                {"kind": "table", "headers": ["項目", "結果"], "rows": [["構造検証", "合格"], ["暗号化", "有効"]]},
                {"kind": "image", "artifactId": img_id, "caption": "検証図版1", "widthInches": 3.5},
            ],
        },
    )
    res = svc.generate(owner, req)
    assert res["status"] == "done"
    assert res["inspection"]["passed"] is True
    assert res["inspection"]["verifier"] == "python-docx"
    assert res["inspection"]["paragraphCount"] >= 4
    assert "downloadUrl" in res["artifact"]
    assert "storageKey" not in res["artifact"]

    _, raw = svc.download_artifact(owner, res["artifact"]["artifactId"])
    reopened = docx.Document(io.BytesIO(raw))
    full_text = "\n".join(p.text for p in reopened.paragraphs)
    assert "AI基盤 月次報告書" in full_text
    assert "日本語フォント設定と表組みの検証を実施しました。" in full_text
    assert len(reopened.tables) == 1
    assert len(reopened.inline_shapes) == 1

    # Unsupported visual preview must be explicitly marked unavailable.
    vis = svc.inspect_artifact(owner, res["artifact"]["artifactId"], preview_mode="visual")
    assert vis["preview"]["available"] is False
    assert vis["preview"]["reason"] == "OFFICE_RASTER_PREVIEW_UNAVAILABLE"


def test_generate_xlsx_with_formulas_and_injection_sanitization(tmp_path: Path) -> None:
    svc, _, _ = _make_service(tmp_path)
    owner = _principal("1")

    req = GenerationRequestV1(
        format="xlsx",
        fileName="売上集計.xlsx",
        plan={
            "title": "売上集計表",
            "sheets": [
                {
                    "name": "売上",
                    "columns": [{"index": 0, "width": 24}, {"index": 1, "width": 16}],
                    "rows": [
                        ["項目", "金額"],
                        ["製品A", 1200],
                        ["製品B", 1800],
                        ["合計", {"kind": "formula", "formula": "=SUM(B2:B3)"}],
                        ["=CMD('calc')", "+1+1"],
                        ["-evil", "@SUM(1,2)"],
                    ],
                    "chart": {
                        "chartType": "column",
                        "title": "製品別売上",
                        "categoriesRange": "A2:A3",
                        "valuesRange": "B2:B3",
                        "anchorCell": "D2",
                    },
                }
            ],
        },
    )
    res = svc.generate(owner, req)
    assert res["manifest"]["formulasEvaluated"] is False
    assert res["inspection"]["formulasEvaluated"] is False
    assert any(w.startswith("SPREADSHEET_FORMULA_INJECTION_SANITIZED:") for w in res["manifest"]["warnings"])
    assert "FORMULAS_NOT_EVALUATED_IN_PROCESS" in res["manifest"]["warnings"]
    assert res["inspection"]["formulaCells"] == [{"sheet": "売上", "cell": "B4", "formula": "=SUM(B2:B3)"}]

    _, raw = svc.download_artifact(owner, res["artifact"]["artifactId"])
    wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=False)
    try:
        ws = wb["売上"]
        assert ws["B2"].value == 1200
        assert ws["B3"].value == 1800
        assert ws["B4"].value == "=SUM(B2:B3)"
        assert ws["A5"].value == "'=CMD('calc')"
        assert ws["B5"].value == "'+1+1"
        assert ws["A6"].value == "'-evil"
        assert ws["B6"].value == "'@SUM(1,2)"
    finally:
        wb.close()


def test_generate_3_slide_pptx_and_partial_revision_preserves_v1_and_v2(tmp_path: Path) -> None:
    svc, _, resolver = _make_service(tmp_path)
    owner = _principal("1")
    img_id = str(uuid7())
    resolver.register(owner, img_id, _make_png_bytes())

    req = GenerationRequestV1(
        format="pptx",
        fileName="市場分析.pptx",
        plan={
            "title": "市場分析プレゼン",
            "aspectRatio": "16:9",
            "language": "ja",
            "slides": [
                {
                    "layout": "title",
                    "title": "市場分析レポート",
                    "subtitle": "2026年Q4",
                    "speakerNotes": "表紙ノート",
                },
                {
                    "layout": "chart",
                    "title": "四半期推移チャート",
                    "bullets": ["順調な成長", "自動化効果"],
                    "chart": {
                        "chartType": "column",
                        "title": "売上推移",
                        "categories": ["Q1", "Q2", "Q3"],
                        "series": [{"name": "実績", "values": [100.0, 130.0, 165.0]}],
                    },
                    "speakerNotes": "2枚目の解説",
                },
                {
                    "layout": "table",
                    "title": "第3スライド（初版）",
                    "table": {"headers": ["指標", "値"], "rows": [["件数", "42"]]},
                    "image": {"artifactId": img_id, "caption": "図表"},
                    "speakerNotes": "初版ノート",
                },
            ],
        },
    )
    v1_res = svc.generate(owner, req)
    v1_id = v1_res["artifact"]["artifactId"]
    assert v1_res["artifact"]["version"] == 1
    assert v1_res["artifact"]["parentArtifactId"] is None
    assert v1_res["inspection"]["slideCount"] == 3

    # Partial revision of slide 3 ONLY -> produces v2 while keeping v1 immutable and retrievable.
    rev = RevisionRequestV1(
        slideUpdates=[
            PptxSlidePatchV1(
                slideNumber=3,
                slide=PptxSlideSpec(
                    layout="title_content",
                    title="第3スライド（改訂版v2）",
                    bullets=["改訂ポイントA", "改訂ポイントB"],
                    speakerNotes="改訂後ノート",
                ),
            )
        ]
    )
    v2_res = svc.revise(owner, v1_id, rev)
    v2_id = v2_res["artifact"]["artifactId"]
    assert v2_id != v1_id
    assert v2_res["artifact"]["version"] == 2
    assert v2_res["artifact"]["parentArtifactId"] == v1_id
    assert v2_res["artifact"]["versionGroupId"] == v1_res["artifact"]["versionGroupId"]
    assert v2_res["inspection"]["slideCount"] == 3

    _, v1_bytes = svc.download_artifact(owner, v1_id)
    _, v2_bytes = svc.download_artifact(owner, v2_id)
    prs1 = pptx.Presentation(io.BytesIO(v1_bytes))
    prs2 = pptx.Presentation(io.BytesIO(v2_bytes))
    assert len(prs1.slides) == 3
    assert len(prs2.slides) == 3
    slide3_v1_texts = "\n".join(s.text_frame.text for s in prs1.slides[2].shapes if s.has_text_frame)
    slide3_v2_texts = "\n".join(s.text_frame.text for s in prs2.slides[2].shapes if s.has_text_frame)
    assert "第3スライド（初版）" in slide3_v1_texts
    assert "第3スライド（改訂版v2）" in slide3_v2_texts
    assert "市場分析レポート" in "\n".join(s.text_frame.text for s in prs2.slides[0].shapes if s.has_text_frame)

    detail = svc.get_artifact(owner, v2_id)
    assert [v["version"] for v in detail["versions"]] == [1, 2]


def test_generate_pdf_png_svg_and_csp_html(tmp_path: Path) -> None:
    svc, _, _ = _make_service(tmp_path)
    owner = _principal("1")

    pdf_res = svc.generate(
        owner,
        GenerationRequestV1(
            format="pdf",
            fileName="日本語資料.pdf",
            plan={
                "title": "日本語PDFテスト",
                "language": "ja",
                "blocks": [
                    {"kind": "heading", "text": "1ページ目", "level": 1},
                    {"kind": "paragraph", "text": "日本語テキストと表の描画確認。"},
                    {"kind": "table", "headers": ["項目", "数値"], "rows": [["テスト", "100"]]},
                    {"kind": "page_break"},
                    {"kind": "heading", "text": "2ページ目", "level": 1},
                    {"kind": "paragraph", "text": "改ページ後の本文です。"},
                ],
            },
        ),
    )
    assert pdf_res["inspection"]["passed"] is True
    assert pdf_res["inspection"]["pageCount"] >= 2
    assert pdf_res["inspection"]["previewAvailable"] is False
    assert pdf_res["inspection"]["previewReason"] == "PDF_PREVIEW_RENDERER_UNAVAILABLE"
    _, pdf_bytes = svc.download_artifact(owner, pdf_res["artifact"]["artifactId"])
    assert pdf_bytes.startswith(b"%PDF-")

    png_res = svc.generate(
        owner,
        GenerationRequestV1(
            format="png",
            fileName="売上チャート.png",
            plan={
                "title": "四半期売上チャート",
                "chartType": "bar",
                "xLabel": "四半期",
                "yLabel": "金額",
                "categories": ["Q1", "Q2", "Q3"],
                "series": [{"name": "売上", "values": [12.5, 19.0, 24.2]}],
                "widthPx": 800,
                "heightPx": 450,
            },
        ),
    )
    assert png_res["inspection"]["passed"] is True
    assert png_res["inspection"]["previewAvailable"] is True
    assert png_res["inspection"]["previewKind"] == "image"
    _, png_bytes = svc.download_artifact(owner, png_res["artifact"]["artifactId"])
    with Image.open(io.BytesIO(png_bytes)) as im:
        assert im.size == (800, 450)

    svg_res = svc.generate(
        owner,
        GenerationRequestV1(
            format="svg",
            fileName="trend.svg",
            plan={
                "title": "トレンド図",
                "chartType": "line",
                "categories": ["1月", "2月", "3月"],
                "series": [{"name": "件数", "values": [5.0, 9.0, 14.0]}],
            },
        ),
    )
    assert svg_res["inspection"]["passed"] is True
    _, svg_bytes = svc.download_artifact(owner, svg_res["artifact"]["artifactId"])
    assert b"<svg" in svg_bytes

    html_res = svc.generate(
        owner,
        GenerationRequestV1(
            format="html",
            fileName="report.html",
            plan={
                "title": "安全レポート & サマリー",
                "subtitle": "CSP保護済み",
                "language": "ja",
                "sections": [
                    {
                        "heading": "セクション1",
                        "paragraphs": ["テキスト内の <tag> は自動エスケープされます。"],
                        "table": {"headers": ["A", "B"], "rows": [["1", "2"]]},
                    }
                ],
            },
        ),
    )
    assert html_res["inspection"]["passed"] is True
    assert html_res["inspection"]["previewKind"] == "html_sandbox"
    _, html_bytes = svc.download_artifact(owner, html_res["artifact"]["artifactId"])
    html_text = html_bytes.decode("utf-8")
    assert 'http-equiv="Content-Security-Policy"' in html_text
    assert "&lt;tag&gt;" in html_text


def test_negative_security_and_isolation_cases(tmp_path: Path) -> None:
    svc, store, resolver = _make_service(tmp_path)
    owner_a = _principal("1")
    owner_b = _principal("2")

    # 1. Cross-owner or missing image artifact rejected (404).
    img_b = str(uuid7())
    resolver.register(owner_b, img_b, _make_png_bytes())
    with pytest.raises(ArtifactGenError) as exc_img:
        svc.generate(
            owner_a,
            GenerationRequestV1(
                format="docx",
                fileName="cross.docx",
                plan={
                    "title": "Cross",
                    "blocks": [{"kind": "image", "artifactId": img_b}],
                },
            ),
        )
    assert exc_img.value.code == "IMAGE_NOT_FOUND"

    # 2. Path traversal / unsafe paths rejected.
    for bad_name in ("../evil.docx", "/etc/passwd.docx", "dir\\evil.docx", "C:evil.pdf"):
        with pytest.raises(ArtifactGenError) as exc_path:
            GenerationRequestV1(
                format="docx",
                fileName=bad_name,
                plan={"title": "Test", "blocks": [{"kind": "paragraph", "text": "ok"}]},
            )
        assert exc_path.value.code == "UNSAFE_PATH"

    # 3. External URLs in HTML / fileName / dangerous spreadsheet formulas rejected.
    with pytest.raises(ArtifactGenError) as exc_url:
        GenerationRequestV1(
            format="html",
            fileName="ext.html",
            plan={
                "title": "Ext",
                "sections": [{"heading": "Link", "paragraphs": ["See https://evil.example/payload"]}],
            },
        )
    assert exc_url.value.code == "EXTERNAL_URL_FORBIDDEN"

    with pytest.raises(ArtifactGenError) as exc_script:
        GenerationRequestV1(
            format="html",
            fileName="xss.html",
            plan={
                "title": "XSS",
                "sections": [{"heading": "S", "paragraphs": ["<script>alert(1)</script>"]}],
            },
        )
    assert exc_script.value.code == "POLICY_DENIED"

    with pytest.raises(ArtifactGenError) as exc_formula:
        GenerationRequestV1(
            format="xlsx",
            fileName="bad.xlsx",
            plan={
                "title": "Bad",
                "sheets": [{"name": "S1", "rows": [[{"kind": "formula", "formula": '=WEBSERVICE("https://x.test")'}]]}],
            },
        )
    assert exc_formula.value.code == "POLICY_DENIED"

    # 4. DeckCraft slot fails closed until attested binary exists.
    with pytest.raises(ArtifactGenError) as exc_dc:
        svc.generate(
            owner_a,
            GenerationRequestV1(
                format="pptx",
                fileName="dc.pptx",
                plan={
                    "title": "DC",
                    "deckBackend": "deckcraft-mcp",
                    "slides": [{"layout": "title", "title": "Slide 1"}],
                },
            ),
        )
    assert exc_dc.value.code == "POLICY_DENIED"

    # 5. Cross-owner artifact read/download/revise/revoke fails closed (404).
    res_a = svc.generate(
        owner_a,
        GenerationRequestV1(
            format="html",
            fileName="private.html",
            plan={"title": "Private", "sections": [{"heading": "H", "paragraphs": ["Secret"]}]},
        ),
    )
    art_a_id = res_a["artifact"]["artifactId"]
    for fn in (
        lambda: svc.get_artifact(owner_b, art_a_id),
        lambda: svc.download_artifact(owner_b, art_a_id),
        lambda: svc.revoke_artifact(owner_b, art_a_id),
    ):
        with pytest.raises(ArtifactGenError) as exc_acl:
            fn()
        assert exc_acl.value.code == "ARTIFACT_NOT_FOUND"
        assert exc_acl.value.http_status == 404

    with pytest.raises(ArtifactGenError) as exc_parent:
        svc.revise(owner_b, art_a_id, RevisionRequestV1(title="Hijack"))
    assert exc_parent.value.code == "PARENT_NOT_FOUND"

    # 6. Oversized output cap rejected cleanly.
    tiny_limits = GenerationLimits(max_output_bytes=128)
    tiny_svc, _, _ = _make_service(tmp_path / "tiny", limits=tiny_limits)
    with pytest.raises(ArtifactGenError) as exc_big:
        tiny_svc.generate(
            owner_a,
            GenerationRequestV1(
                format="html",
                fileName="big.html",
                plan={"title": "Big", "sections": [{"heading": "H", "paragraphs": ["A" * 500]}]},
            ),
        )
    assert exc_big.value.code == "MAX_INPUT"
    assert tiny_svc.list_artifacts(owner_a) == []
    assert store.list_artifacts(owner_a) != []  # owner_a's original service still intact


def test_worker_timeout_and_cancel_never_publish_done_or_partial(tmp_path: Path) -> None:
    slow_cmd = [sys.executable, "-c", "import sys, time; sys.stdin.read(); time.sleep(5)"]
    slow_worker = SubprocessArtifactWorker(cmd_override=slow_cmd)
    svc, store, _ = _make_service(tmp_path, worker=slow_worker)
    owner = _principal("1")

    req_timeout = GenerationRequestV1(
        format="html",
        fileName="timeout.html",
        plan={"title": "Timeout", "sections": [{"heading": "H", "paragraphs": ["Body"]}]},
        idempotencyKey="timeout-key-1",
        timeoutSeconds=0.25,
    )
    with pytest.raises(ArtifactGenError) as exc_to:
        svc.generate(owner, req_timeout)
    assert exc_to.value.code == "GENERATION_TIMEOUT"
    job_to = store.get_job_by_idempotency(owner, "timeout-key-1")
    assert job_to is not None
    assert job_to.status == "timed_out"
    assert job_to.artifact_id is None
    assert svc.list_artifacts(owner) == []

    # Cancel while worker is running
    cancel_evt = threading.Event()
    timer = threading.Timer(0.15, cancel_evt.set)
    timer.start()
    try:
        req_cancel = GenerationRequestV1(
            format="html",
            fileName="cancel.html",
            plan={"title": "Cancel", "sections": [{"heading": "H", "paragraphs": ["Body"]}]},
            idempotencyKey="cancel-key-1",
            timeoutSeconds=5.0,
        )
        with pytest.raises(ArtifactGenError) as exc_can:
            svc.generate(owner, req_cancel, cancel_event=cancel_evt)
        assert exc_can.value.code == "CANCELLED"
    finally:
        timer.cancel()
    job_can = store.get_job_by_idempotency(owner, "cancel-key-1")
    assert job_can is not None
    assert job_can.status == "cancelled"
    assert job_can.artifact_id is None
    assert svc.list_artifacts(owner) == []
    assert list((tmp_path / "blobs" / "artifacts").rglob("*.bin")) == []


def test_availability_flag_default_off_and_production_fail_closed() -> None:
    assert artgen_availability_decision(profile="development", enabled_env="0") == (False, "ARTGEN_DISABLED")
    assert artgen_availability_decision(profile="production", enabled_env="1", attested_worker_env="0") == (
        False,
        "ARTGEN_PRODUCTION_DISABLED",
    )
    assert artgen_availability_decision(profile="production", enabled_env="1", attested_worker_env="1") == (
        False,
        "ARTGEN_PRODUCTION_DISABLED",
    )
    assert artgen_availability_decision(profile="development", enabled_env="1") == (True, "OK")


def test_art_idempotency_conflict_concurrent_revisions_lost_ack_and_fence(tmp_path: Path) -> None:
    svc, store, _ = _make_service(tmp_path)
    owner = _principal("1")

    req1 = GenerationRequestV1(
        format="html",
        fileName="idem.html",
        plan={"title": "Idem v1", "sections": [{"heading": "H", "paragraphs": ["Hello"]}]},
        idempotencyKey="art-idem-1",
    )
    res1 = svc.generate(owner, req1)
    assert res1["artifact"]["metadataEncrypted"] is False

    # Same idempotencyKey + same payload returns cached done artifact cleanly without re-running worker.
    res1_dup = svc.generate(owner, req1)
    assert res1_dup["jobId"] == res1["jobId"]
    assert res1_dup["artifact"]["artifactId"] == res1["artifact"]["artifactId"]

    # T06: Same idempotencyKey + different payload raises 409 IDEMPOTENCY_KEY_CONFLICT.
    req1_diff = GenerationRequestV1(
        format="html",
        fileName="idem.html",
        plan={"title": "Different Title", "sections": [{"heading": "H", "paragraphs": ["Hello"]}]},
        idempotencyKey="art-idem-1",
    )
    with pytest.raises(ArtifactGenError) as exc_conflict:
        svc.generate(owner, req1_diff)
    assert exc_conflict.value.code == "IDEMPOTENCY_KEY_CONFLICT"
    assert exc_conflict.value.http_status == 409

    # ART-04 + atomic revision version allocation under store lock.
    rev = RevisionRequestV1(title="Idem v2")
    res2 = svc.revise(owner, res1["artifact"]["artifactId"], rev)
    assert res2["reviseMode"] == "plan_regeneration"
    assert res2["artifact"]["version"] == 2

    # T08: Pre-commit fence rejection aborts before blob or artifact is committed.
    blobs_before = set((tmp_path / "blobs" / "artifacts").rglob("*.bin"))
    with pytest.raises(ArtifactGenError) as exc_fence:
        svc.generate(
            owner,
            GenerationRequestV1(
                format="html",
                fileName="fenced.html",
                plan={"title": "Fenced", "sections": [{"heading": "H", "paragraphs": ["P"]}]},
                idempotencyKey="art-fenced-1",
            ),
            pre_commit_fence=lambda: (_ for _ in ()).throw(RuntimeError("lease lost")),
        )
    assert exc_fence.value.code == "FENCE_REJECTED"
    assert set((tmp_path / "blobs" / "artifacts").rglob("*.bin")) == blobs_before
    fenced_job = store.get_job_by_idempotency(owner, "art-fenced-1")
    assert fenced_job is not None and fenced_job.status == "cancelled"

    # T07: Lost ACK after commit_artifact succeeds in DB recovers committed artifact instead of deleting blob/marking failed.
    orig_commit = store.commit_artifact

    def _lost_ack_commit(*args, **kwargs):  # type: ignore[no-untyped-def]
        orig_commit(*args, **kwargs)
        raise TimeoutError("simulated lost DB commit ACK")

    store.commit_artifact = _lost_ack_commit  # type: ignore[method-assign]
    recovered = svc.generate(
        owner,
        GenerationRequestV1(
            format="html",
            fileName="lost-ack.html",
            plan={"title": "LostAck", "sections": [{"heading": "H", "paragraphs": ["OK"]}]},
            idempotencyKey="art-lost-ack-1",
        ),
    )
    assert recovered["status"] == "done"
    _, raw_recovered = svc.download_artifact(owner, recovered["artifact"]["artifactId"])
    assert b"LostAck" in raw_recovered
    store.commit_artifact = orig_commit  # type: ignore[method-assign]

    # R2-04 / M3: Single-TX publish fence rejecting after put_blob rolls back commit, cleans staged blob, cancels job.
    blobs_before_tx = set((tmp_path / "blobs" / "artifacts").rglob("*.bin"))
    with pytest.raises(ArtifactGenError) as exc_tx_fence:
        svc.generate(
            owner,
            GenerationRequestV1(
                format="html",
                fileName="tx-fenced.html",
                plan={"title": "TxFenced", "sections": [{"heading": "H", "paragraphs": ["P"]}]},
                idempotencyKey="art-tx-fenced-1",
            ),
            commit_tx_fence=lambda _c: (_ for _ in ()).throw(
                ArtifactGenError("FENCED", "run fence lost inside commit TX", http_status=409)
            ),
        )
    assert exc_tx_fence.value.code == "FENCED"
    assert set((tmp_path / "blobs" / "artifacts").rglob("*.bin")) == blobs_before_tx
    tx_fenced_job = store.get_job_by_idempotency(owner, "art-tx-fenced-1")
    assert tx_fenced_job is not None
    assert tx_fenced_job.status == "cancelled"
    assert tx_fenced_job.artifact_id is None
