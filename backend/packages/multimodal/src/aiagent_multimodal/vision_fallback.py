"""External Vision Fallback policy, crop redaction, and ModelGateway adapter (SPEC-GAP-0069).

Fail-closed design:
- Local-first: if local parsing/OCR already resolved all requested fields cleanly,
  zero external calls are made and the decision is ``LOCAL_SUFFICIENT``.
- Mandatory gates checked in deterministic order before any external gateway call:
  1. Explicit user consent (``allow_external_vision=True`` + consent flag/token) -> ``VISION_CONSENT_REQUIRED``
  2. Attested provider capability via ModelGateway (NO direct provider HTTP) -> ``VISION_PROVIDER_UNAVAILABLE``
  3. Pricing & budget (``<= $0.20`` and ``MmiLimits.max_vision_cost_usd`` / ``max_vision_tokens``
     via ModelGateway Cost Guard) -> ``MODEL_BUDGET``
  4. Data retention policy (``zero_retention`` or explicitly consented policy) -> ``VISION_RETENTION_POLICY_BLOCKED``
  5. Image scope & redaction (``<= 3`` crops, ``<= 4MP`` per crop, ALL EXIF/GPS stripped,
     PII/region redaction boxes blacked out via Pillow before hashing/sending)
  6. Result provenance & re-anchoring: every vision proposal carries full gateway provenance
     and starts as ``verification="unverified"`` until independently re-anchored.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol, runtime_checkable

from PIL import Image, ImageDraw, ImageOps
from PIL.PngImagePlugin import PngInfo

from .contracts import MmiCandidate, MmiRequestV1, MmiSourceLocator
from .errors import MmiError
from .limits import MmiLimits
from .parsers.base import Document

HARD_MAX_VISION_COST_USD: Final[Decimal] = Decimal("0.20")
HARD_MAX_VISION_CROPS: Final[int] = 3
HARD_MAX_CROP_PIXELS: Final[int] = 4_000_000
DEFAULT_LOW_CONFIDENCE_THRESHOLD: Final[float] = 60.0
ZERO_RETENTION_POLICY: Final[str] = "zero_retention"

DECISION_LOCAL_SUFFICIENT: Final[str] = "LOCAL_SUFFICIENT"
DECISION_ALLOWED: Final[str] = "ALLOWED"
DECISION_CONSENT_REQUIRED: Final[str] = "VISION_CONSENT_REQUIRED"
DECISION_PROVIDER_UNAVAILABLE: Final[str] = "VISION_PROVIDER_UNAVAILABLE"
DECISION_MODEL_BUDGET: Final[str] = "MODEL_BUDGET"
DECISION_RETENTION_BLOCKED: Final[str] = "VISION_RETENTION_POLICY_BLOCKED"
DECISION_SCOPE_EXCEEDED: Final[str] = "VISION_SCOPE_EXCEEDED"
DECISION_CROP_TOO_LARGE: Final[str] = "VISION_CROP_TOO_LARGE"
DECISION_INVALID_IMAGE: Final[str] = "VISION_INVALID_IMAGE"


def _to_decimal(value: Decimal | str | int | float | None) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _validate_normalized_bbox(bbox: Sequence[float]) -> tuple[float, float, float, float]:
    if len(bbox) != 4:
        raise ValueError("normalized_bbox must have 4 coordinates [x0, y0, x1, y1]")
    x0, y0, x1, y1 = (float(v) for v in bbox)
    if any(v < 0.0 or v > 1.0 for v in (x0, y0, x1, y1)) or x1 <= x0 or y1 <= y0:
        raise ValueError("normalized_bbox must lie in [0, 1]^4 with x1 > x0 and y1 > y0")
    return (x0, y0, x1, y1)


@dataclass(frozen=True, slots=True)
class VisionConsent:
    """Explicit user consent envelope required before any external vision call."""

    granted: bool = False
    consent_token: str = ""
    consented_retention_policies: tuple[str, ...] = ()
    granted_by_user_id: str | None = None

    @property
    def is_valid(self) -> bool:
        return bool(self.granted and isinstance(self.consent_token, str) and self.consent_token.strip())

    def allows_retention_policy(self, policy: str | None) -> bool:
        if not policy or not isinstance(policy, str):
            return False
        normalized = policy.strip().lower()
        if normalized == ZERO_RETENTION_POLICY:
            return True
        return normalized in {p.strip().lower() for p in self.consented_retention_policies if isinstance(p, str)}


@dataclass(frozen=True, slots=True)
class VisionProviderAttestation:
    """Provider capability & retention attestation issued by ModelGateway."""

    available: bool
    provider: str = ""
    model: str = ""
    via_model_gateway: bool = True
    supports_vision: bool = True
    retention_policy: str = ""
    estimated_cost_usd: Decimal | str | None = None
    estimated_tokens: int = 0
    reason: str = ""

    @property
    def is_attested(self) -> bool:
        return bool(
            self.available
            and self.via_model_gateway
            and self.supports_vision
            and self.provider.strip()
            and self.model.strip()
        )


@dataclass(frozen=True, slots=True)
class VisionFallbackPolicy:
    """Fail-closed policy governing external vision fallback (SPEC-GAP-0069)."""

    local_first: bool = True
    require_explicit_consent: bool = True
    require_model_gateway: bool = True
    max_cost_usd: Decimal = HARD_MAX_VISION_COST_USD
    max_tokens: int = 4_096
    max_crops: int = HARD_MAX_VISION_CROPS
    max_crop_pixels: int = HARD_MAX_CROP_PIXELS
    require_zero_retention_or_consent: bool = True
    require_exif_strip: bool = True
    require_pii_redaction: bool = True
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD

    def __post_init__(self) -> None:
        cost = _to_decimal(self.max_cost_usd)
        if cost is None or cost < Decimal("0") or cost > HARD_MAX_VISION_COST_USD:
            raise ValueError(f"max_cost_usd must be within [0, {HARD_MAX_VISION_COST_USD}]")
        if self.max_crops < 1 or self.max_crops > HARD_MAX_VISION_CROPS:
            raise ValueError(f"max_crops must be within 1..{HARD_MAX_VISION_CROPS}")
        if self.max_crop_pixels < 1 or self.max_crop_pixels > HARD_MAX_CROP_PIXELS:
            raise ValueError(f"max_crop_pixels must be within 1..{HARD_MAX_CROP_PIXELS}")
        if self.max_tokens < 1:
            raise ValueError("max_tokens must be >= 1")

    def effective_max_cost_usd(self, limits: MmiLimits) -> Decimal:
        limit_cost = _to_decimal(limits.max_vision_cost_usd)
        if limit_cost is None or limit_cost < Decimal("0"):
            return Decimal("0.00")
        return min(self.max_cost_usd, limit_cost, HARD_MAX_VISION_COST_USD)

    def effective_max_tokens(self, limits: MmiLimits) -> int:
        return min(self.max_tokens, int(limits.max_vision_tokens))

    def effective_max_crops(self, limits: MmiLimits) -> int:
        return min(self.max_crops, int(limits.max_vision_crops), HARD_MAX_VISION_CROPS)

    def effective_max_crop_pixels(self, limits: MmiLimits) -> int:
        return min(self.max_crop_pixels, int(limits.max_render_pixels_per_page), HARD_MAX_CROP_PIXELS)

    def to_capability_dict(self, *, enabled: bool, reason: str) -> dict[str, Any]:
        return {
            "enabled": bool(enabled),
            "reason": reason,
            "localFirst": self.local_first,
            "requiresExplicitConsent": self.require_explicit_consent,
            "requiresModelGateway": self.require_model_gateway,
            "directProviderHttpAllowed": False,
            "maxCostUsd": f"{self.max_cost_usd:.2f}",
            "maxTokens": self.max_tokens,
            "maxCrops": self.max_crops,
            "maxCropPixels": self.max_crop_pixels,
            "retentionPolicy": "zero_retention_or_explicit_consent",
            "exifStrippingRequired": self.require_exif_strip,
            "piiRedactionRequired": self.require_pii_redaction,
            "verificationPolicy": "unverified_until_independently_reanchored",
        }


@dataclass(frozen=True, slots=True)
class VisionFallbackDecision:
    """Auditable gate verdict for an external vision fallback attempt."""

    allowed: bool
    code: str
    reason: str
    invoked: bool = False
    provider: str | None = None
    model: str | None = None
    estimated_cost_usd: str | None = None
    estimated_tokens: int = 0
    crop_count: int = 0
    crop_sha256s: tuple[str, ...] = ()
    gate_failed: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "invoked": self.invoked,
            "provider": self.provider,
            "model": self.model,
            "estimatedCostUsd": self.estimated_cost_usd,
            "estimatedTokens": self.estimated_tokens,
            "cropCount": self.crop_count,
            "cropSha256s": list(self.crop_sha256s),
            "gateFailed": self.gate_failed,
        }


@dataclass(frozen=True, slots=True)
class CropSpec:
    """Normalized crop specification prior to redaction & EXIF stripping."""

    crop_id: str
    normalized_bbox: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    redacted_regions: tuple[tuple[float, float, float, float], ...] = ()
    page1: int | None = None


@dataclass(frozen=True, slots=True)
class RedactedCrop:
    """EXIF/GPS-stripped, PII-redacted image crop safe to forward to ModelGateway."""

    crop_id: str
    image_bytes: bytes
    width_px: int
    height_px: int
    crop_sha256: str
    source_artifact_id: str
    source_sha256: str
    normalized_bbox: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    redacted_regions: tuple[tuple[float, float, float, float], ...] = ()
    mime_type: str = "image/png"
    exif_stripped: bool = True
    redacted: bool = True
    page1: int | None = None

    def __post_init__(self) -> None:
        if self.width_px < 1 or self.height_px < 1:
            raise ValueError("crop dimensions must be positive")
        if self.pixels > HARD_MAX_CROP_PIXELS:
            raise ValueError(f"crop exceeds 4MP ceiling ({self.pixels} > {HARD_MAX_CROP_PIXELS})")
        if not self.exif_stripped or not self.redacted:
            raise ValueError("RedactedCrop must be EXIF-stripped and redacted")
        expected_sha = hashlib.sha256(self.image_bytes).hexdigest()
        if self.crop_sha256 != expected_sha:
            raise ValueError("crop_sha256 must match sha256(image_bytes)")

    @property
    def pixels(self) -> int:
        return self.width_px * self.height_px


def prepare_redacted_crop(
    raw_image_bytes: bytes,
    *,
    crop_id: str,
    source_artifact_id: str,
    source_sha256: str,
    normalized_bbox: Sequence[float] = (0.0, 0.0, 1.0, 1.0),
    redacted_regions: Sequence[Sequence[float]] = (),
    max_crop_pixels: int = HARD_MAX_CROP_PIXELS,
    page1: int | None = None,
) -> RedactedCrop:
    """Crop an image, strip ALL EXIF/GPS/auxiliary metadata, and black out redacted PII boxes.

    Redacted regions are specified in normalized ``[x0, y0, x1, y1]`` coordinates relative
    to the cropped region (each coordinate in ``[0.0, 1.0]``).
    """
    bbox = _validate_normalized_bbox(normalized_bbox)
    validated_redactions = tuple(_validate_normalized_bbox(r) for r in redacted_regions)
    pixel_limit = min(int(max_crop_pixels), HARD_MAX_CROP_PIXELS)

    try:
        with Image.open(io.BytesIO(raw_image_bytes)) as opened:
            # Apply EXIF orientation to pixels, then discard all metadata by creating a clean RGB copy.
            oriented = ImageOps.exif_transpose(opened)
            rgb = oriented.convert("RGB")
            full_w, full_h = rgb.size
            x0 = max(0, min(full_w - 1, round(bbox[0] * full_w)))
            y0 = max(0, min(full_h - 1, round(bbox[1] * full_h)))
            x1 = max(x0 + 1, min(full_w, round(bbox[2] * full_w)))
            y1 = max(y0 + 1, min(full_h, round(bbox[3] * full_h)))
            cropped = rgb.crop((x0, y0, x1, y1))
            crop_w, crop_h = cropped.size
            if crop_w * crop_h > pixel_limit:
                raise MmiError(
                    "PIXEL_LIMIT",
                    f"vision crop exceeds pixel limit ({crop_w * crop_h} > {pixel_limit})",
                )
            # Copy raw pixels into a brand-new Image so zero EXIF/GPS/ICC/XMP metadata can survive.
            clean = Image.new("RGB", (crop_w, crop_h))
            clean.paste(cropped, (0, 0))
    except MmiError:
        raise
    except Exception as exc:
        raise MmiError("BAD_ARCHIVE", "failed to decode image for vision redaction") from exc

    if validated_redactions:
        draw = ImageDraw.Draw(clean)
        for rx0, ry0, rx1, ry1 in validated_redactions:
            px0 = max(0, min(crop_w - 1, round(rx0 * crop_w)))
            py0 = max(0, min(crop_h - 1, round(ry0 * crop_h)))
            px1 = max(px0 + 1, min(crop_w, round(rx1 * crop_w)))
            py1 = max(py0 + 1, min(crop_h, round(ry1 * crop_h)))
            draw.rectangle([px0, py0, px1, py1], fill=(0, 0, 0))

    buf = io.BytesIO()
    clean.save(buf, format="PNG", pnginfo=PngInfo())
    sanitized_bytes = buf.getvalue()
    crop_sha = hashlib.sha256(sanitized_bytes).hexdigest()
    return RedactedCrop(
        crop_id=crop_id,
        image_bytes=sanitized_bytes,
        width_px=crop_w,
        height_px=crop_h,
        crop_sha256=crop_sha,
        source_artifact_id=source_artifact_id,
        source_sha256=source_sha256,
        normalized_bbox=bbox,
        redacted_regions=validated_redactions,
        mime_type="image/png",
        exif_stripped=True,
        redacted=True,
        page1=page1,
    )


@dataclass(frozen=True, slots=True)
class VisionProposal:
    """Raw structured proposal returned by the ModelGateway vision callback."""

    field_key: str
    raw_text: str | None
    normalized: Mapping[str, Any] | None = None
    confidence: float | None = None
    crop_id: str | None = None
    conditions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VisionGatewayResponse:
    """Structured response from ModelGateway's vision execution callback."""

    proposals: tuple[VisionProposal, ...] = ()
    actual_cost_usd: Decimal | str | None = None
    actual_tokens: int = 0
    attempt_id: str | None = None


@dataclass(frozen=True, slots=True)
class VisionFallbackResult:
    decision: VisionFallbackDecision
    candidates: tuple[MmiCandidate, ...] = ()
    crops: tuple[RedactedCrop, ...] = ()
    actual_cost_usd: str | None = None
    actual_tokens: int = 0


@runtime_checkable
class ModelGatewayCostGuard(Protocol):
    """Protocol for ModelGateway Cost Guard budget checks."""

    def check_vision_budget(
        self,
        *,
        estimated_cost_usd: Decimal,
        estimated_tokens: int,
        max_cost_usd: Decimal,
        max_tokens: int,
        provider: str,
        model: str,
    ) -> tuple[bool, str]: ...


class ModelGatewayVisionAdapter:
    """Adapter routing vision fallback exclusively through ModelGateway callbacks.

    This adapter NEVER performs direct provider HTTP calls. All provider capability
    attestation, cost guard checks, and model invocations go through injected
    ModelGateway callbacks.
    """

    def __init__(
        self,
        *,
        attest_fn: Callable[[], VisionProviderAttestation] | None = None,
        invoke_fn: Callable[[Sequence[RedactedCrop], Sequence[str], VisionProviderAttestation], VisionGatewayResponse]
        | None = None,
        cost_guard: ModelGatewayCostGuard | Callable[..., tuple[bool, str]] | None = None,
        policy: VisionFallbackPolicy | None = None,
    ) -> None:
        self._attest_fn = attest_fn
        self._invoke_fn = invoke_fn
        self._cost_guard = cost_guard
        self.policy = policy or VisionFallbackPolicy()

    def attest_capability(self) -> VisionProviderAttestation:
        if self._attest_fn is None:
            return VisionProviderAttestation(
                available=False,
                via_model_gateway=True,
                supports_vision=False,
                reason="no vision provider attested in ModelGateway",
            )
        att = self._attest_fn()
        if not isinstance(att, VisionProviderAttestation):
            return VisionProviderAttestation(
                available=False,
                via_model_gateway=False,
                supports_vision=False,
                reason="invalid provider attestation returned by ModelGateway",
            )
        return att

    def is_ready(self) -> bool:
        """Truthful readiness probe for `/v1/multimodal/capabilities`."""
        if self._attest_fn is None or self._invoke_fn is None:
            return False
        att = self.attest_capability()
        if not att.is_attested:
            return False
        return bool(att.retention_policy and att.retention_policy.strip())

    def capability_metadata(self) -> tuple[bool, dict[str, Any]]:
        ready = self.is_ready()
        if not ready:
            att = self.attest_capability()
            reason = att.reason or DECISION_PROVIDER_UNAVAILABLE
            return False, self.policy.to_capability_dict(enabled=False, reason=reason)
        att = self.attest_capability()
        meta = self.policy.to_capability_dict(enabled=True, reason="READY")
        meta["provider"] = att.provider
        meta["model"] = att.model
        meta["attestedRetentionPolicy"] = att.retention_policy
        return True, meta

    def check_budget(
        self,
        *,
        attestation: VisionProviderAttestation,
        limits: MmiLimits,
        policy: VisionFallbackPolicy | None = None,
    ) -> tuple[bool, str, Decimal, int]:
        eff_policy = policy or self.policy
        max_cost = eff_policy.effective_max_cost_usd(limits)
        max_tokens = eff_policy.effective_max_tokens(limits)
        est_cost = _to_decimal(attestation.estimated_cost_usd)
        est_tokens = int(attestation.estimated_tokens)

        if est_cost is None or est_cost < Decimal("0"):
            return False, "vision pricing unknown or invalid (fail closed)", Decimal("0.00"), est_tokens
        if est_cost > max_cost:
            return False, f"estimated vision cost ${est_cost:.4f} exceeds ceiling ${max_cost:.2f}", est_cost, est_tokens
        if est_tokens < 0 or est_tokens > max_tokens:
            return False, f"estimated vision tokens {est_tokens} exceeds ceiling {max_tokens}", est_cost, est_tokens

        if self._cost_guard is not None:
            if isinstance(self._cost_guard, ModelGatewayCostGuard):
                allowed, guard_reason = self._cost_guard.check_vision_budget(
                    estimated_cost_usd=est_cost,
                    estimated_tokens=est_tokens,
                    max_cost_usd=max_cost,
                    max_tokens=max_tokens,
                    provider=attestation.provider,
                    model=attestation.model,
                )
            else:
                allowed, guard_reason = self._cost_guard(
                    estimated_cost_usd=est_cost,
                    estimated_tokens=est_tokens,
                    max_cost_usd=max_cost,
                    max_tokens=max_tokens,
                    provider=attestation.provider,
                    model=attestation.model,
                )
            if not allowed:
                return False, guard_reason or "rejected by ModelGateway Cost Guard", est_cost, est_tokens

        return True, "budget approved", est_cost, est_tokens

    def run_fallback(
        self,
        *,
        request: MmiRequestV1,
        local_sufficient: bool,
        consent: VisionConsent | None,
        crops: Sequence[RedactedCrop],
        limits: MmiLimits,
        source_artifact_id: str,
        source_sha256: str,
        parser_build_digest: str,
        policy: VisionFallbackPolicy | None = None,
    ) -> VisionFallbackResult:
        eff_policy = policy or self.policy

        # Gate 0: Local-first preference
        if eff_policy.local_first and local_sufficient:
            return VisionFallbackResult(
                decision=VisionFallbackDecision(
                    allowed=False,
                    code=DECISION_LOCAL_SUFFICIENT,
                    reason="local parser/OCR already resolved requested fields cleanly; zero external calls made",
                    invoked=False,
                )
            )

        # Gate 1: Explicit user consent
        if not request.allow_external_vision or consent is None or not consent.is_valid:
            return VisionFallbackResult(
                decision=VisionFallbackDecision(
                    allowed=False,
                    code=DECISION_CONSENT_REQUIRED,
                    reason="explicit allow_external_vision=True and valid user consent token are required",
                    invoked=False,
                    gate_failed="user_consent",
                )
            )

        # Gate 2: Provider capability attested via ModelGateway
        attestation = self.attest_capability()
        if self._invoke_fn is None or not attestation.is_attested:
            return VisionFallbackResult(
                decision=VisionFallbackDecision(
                    allowed=False,
                    code=DECISION_PROVIDER_UNAVAILABLE,
                    reason=attestation.reason or "no vision provider attested via ModelGateway",
                    invoked=False,
                    provider=attestation.provider or None,
                    model=attestation.model or None,
                    gate_failed="provider_capability",
                )
            )

        # Gate 3: Pricing & budget via ModelGateway Cost Guard
        budget_ok, budget_reason, est_cost, est_tokens = self.check_budget(
            attestation=attestation,
            limits=limits,
            policy=eff_policy,
        )
        if not budget_ok:
            return VisionFallbackResult(
                decision=VisionFallbackDecision(
                    allowed=False,
                    code=DECISION_MODEL_BUDGET,
                    reason=budget_reason,
                    invoked=False,
                    provider=attestation.provider,
                    model=attestation.model,
                    estimated_cost_usd=f"{est_cost:.4f}",
                    estimated_tokens=est_tokens,
                    gate_failed="pricing_budget",
                )
            )

        # Gate 4: Data retention policy
        if eff_policy.require_zero_retention_or_consent and not consent.allows_retention_policy(
            attestation.retention_policy
        ):
            return VisionFallbackResult(
                decision=VisionFallbackDecision(
                    allowed=False,
                    code=DECISION_RETENTION_BLOCKED,
                    reason=(
                        f"provider retention policy {attestation.retention_policy!r} is neither "
                        "zero_retention nor explicitly consented"
                    ),
                    invoked=False,
                    provider=attestation.provider,
                    model=attestation.model,
                    estimated_cost_usd=f"{est_cost:.4f}",
                    estimated_tokens=est_tokens,
                    gate_failed="data_retention_policy",
                )
            )

        # Gate 5: Image scope & redaction verification
        max_crops = eff_policy.effective_max_crops(limits)
        max_pixels = eff_policy.effective_max_crop_pixels(limits)
        if not crops:
            return VisionFallbackResult(
                decision=VisionFallbackDecision(
                    allowed=False,
                    code=DECISION_INVALID_IMAGE,
                    reason="no redacted image crops available for external vision",
                    invoked=False,
                    provider=attestation.provider,
                    model=attestation.model,
                    gate_failed="image_scope",
                )
            )
        if len(crops) > max_crops:
            return VisionFallbackResult(
                decision=VisionFallbackDecision(
                    allowed=False,
                    code=DECISION_SCOPE_EXCEEDED,
                    reason=f"crop count {len(crops)} exceeds limit {max_crops}",
                    invoked=False,
                    provider=attestation.provider,
                    model=attestation.model,
                    crop_count=len(crops),
                    gate_failed="image_scope",
                )
            )
        for crop in crops:
            if crop.pixels > max_pixels:
                return VisionFallbackResult(
                    decision=VisionFallbackDecision(
                        allowed=False,
                        code=DECISION_CROP_TOO_LARGE,
                        reason=f"crop {crop.crop_id!r} exceeds pixel limit ({crop.pixels} > {max_pixels})",
                        invoked=False,
                        provider=attestation.provider,
                        model=attestation.model,
                        crop_count=len(crops),
                        gate_failed="image_scope",
                    )
                )
            if not crop.exif_stripped or not crop.redacted:
                return VisionFallbackResult(
                    decision=VisionFallbackDecision(
                        allowed=False,
                        code=DECISION_INVALID_IMAGE,
                        reason=f"crop {crop.crop_id!r} is missing mandatory EXIF stripping or redaction",
                        invoked=False,
                        provider=attestation.provider,
                        model=attestation.model,
                        crop_count=len(crops),
                        gate_failed="image_redaction",
                    )
                )

        # Invoke via ModelGateway callback
        crop_tuple = tuple(crops)
        crop_by_id = {c.crop_id: c for c in crop_tuple}
        response = self._invoke_fn(crop_tuple, tuple(request.requested_fields), attestation)

        # Gate 6: Result provenance & mandatory unverified initial state
        candidates: list[MmiCandidate] = []
        for proposal in response.proposals:
            crop = crop_by_id.get(proposal.crop_id or "") or crop_tuple[0]
            locator = MmiSourceLocator(
                kind="image",
                artifact_id=source_artifact_id,
                source_sha256=source_sha256,
                source_width_px=crop.width_px,
                source_height_px=crop.height_px,
                normalized_bbox=crop.normalized_bbox,
                layer="vision",
            )
            provenance: dict[str, Any] = {
                "source": "external_vision_gateway",
                "provider": attestation.provider,
                "model": attestation.model,
                "crop_sha256": crop.crop_sha256,
                "redacted": True,
                "exif_stripped": True,
                "retention_policy": attestation.retention_policy,
                "sourceSha256": source_sha256,
                "parserBuildDigest": parser_build_digest,
                "normalizerVersion": "vision-fallback/1.0",
            }
            if response.attempt_id:
                provenance["gatewayAttemptId"] = response.attempt_id

            conditions = tuple(dict.fromkeys((*proposal.conditions, "vision_unverified")))
            value_state = "unknown" if proposal.normalized is None else "estimated"
            confidence_raw: float | None = None
            if proposal.confidence is not None:
                cval = float(proposal.confidence)
                confidence_raw = cval * 100.0 if 0.0 <= cval <= 1.0 else max(0.0, min(100.0, cval))

            candidates.append(
                MmiCandidate(
                    field_key=proposal.field_key,
                    raw_text=proposal.raw_text,
                    value_state=value_state,
                    normalized=dict(proposal.normalized) if proposal.normalized is not None else None,
                    conditions=conditions,
                    locator=locator,
                    extraction_method="vision",
                    recognition_confidence_raw=confidence_raw,
                    verification="unverified",
                    provenance=provenance,
                )
            )

        actual_cost_dec = _to_decimal(response.actual_cost_usd) if response.actual_cost_usd is not None else est_cost
        actual_tokens = int(response.actual_tokens) if response.actual_tokens else est_tokens
        decision = VisionFallbackDecision(
            allowed=True,
            code=DECISION_ALLOWED,
            reason="external vision executed via ModelGateway; proposals marked unverified pending re-anchoring",
            invoked=True,
            provider=attestation.provider,
            model=attestation.model,
            estimated_cost_usd=f"{est_cost:.4f}",
            estimated_tokens=est_tokens,
            crop_count=len(crop_tuple),
            crop_sha256s=tuple(c.crop_sha256 for c in crop_tuple),
        )
        return VisionFallbackResult(
            decision=decision,
            candidates=tuple(candidates),
            crops=crop_tuple,
            actual_cost_usd=f"{actual_cost_dec:.4f}" if actual_cost_dec is not None else None,
            actual_tokens=actual_tokens,
        )


def is_local_result_sufficient(
    *,
    document: Document,
    candidates: Sequence[MmiCandidate],
    missing_fields: Sequence[str],
    policy: VisionFallbackPolicy,
) -> bool:
    """Return True when local parsing/OCR cleanly resolved all requested fields."""
    if document.partial or missing_fields or not candidates:
        return False
    for cand in candidates:
        if cand.value_state in {"unknown", "estimated"}:
            return False
        if cand.verification != "anchored":
            return False
        if (
            cand.recognition_confidence_raw is not None
            and float(cand.recognition_confidence_raw) < policy.low_confidence_threshold
        ):
            return False
    return True


def reanchor_vision_candidate(
    candidate: MmiCandidate,
    *,
    anchor_verified: bool,
    reason: str,
) -> MmiCandidate:
    """Transition an unverified vision candidate to anchored or contradicted after independent re-anchoring."""
    if candidate.extraction_method != "vision":
        raise ValueError("reanchor_vision_candidate only applies to extraction_method='vision'")
    new_state = "anchored" if anchor_verified else "contradicted"
    new_provenance = dict(candidate.provenance)
    new_provenance["reanchored"] = anchor_verified
    new_provenance["reanchorReason"] = reason[:500]
    new_conditions = tuple(c for c in candidate.conditions if c != "vision_unverified") if anchor_verified else candidate.conditions
    new_value_state = "observed" if (anchor_verified and candidate.normalized is not None) else candidate.value_state
    return replace(
        candidate,
        verification=new_state,
        value_state=new_value_state,
        conditions=new_conditions,
        provenance=new_provenance,
    )


__all__ = [
    "DECISION_ALLOWED",
    "DECISION_CONSENT_REQUIRED",
    "DECISION_CROP_TOO_LARGE",
    "DECISION_INVALID_IMAGE",
    "DECISION_LOCAL_SUFFICIENT",
    "DECISION_MODEL_BUDGET",
    "DECISION_PROVIDER_UNAVAILABLE",
    "DECISION_RETENTION_BLOCKED",
    "DECISION_SCOPE_EXCEEDED",
    "HARD_MAX_CROP_PIXELS",
    "HARD_MAX_VISION_COST_USD",
    "HARD_MAX_VISION_CROPS",
    "ZERO_RETENTION_POLICY",
    "CropSpec",
    "ModelGatewayCostGuard",
    "ModelGatewayVisionAdapter",
    "RedactedCrop",
    "VisionConsent",
    "VisionFallbackDecision",
    "VisionFallbackPolicy",
    "VisionFallbackResult",
    "VisionGatewayResponse",
    "VisionProposal",
    "VisionProviderAttestation",
    "is_local_result_sufficient",
    "prepare_redacted_crop",
    "reanchor_vision_candidate",
]
