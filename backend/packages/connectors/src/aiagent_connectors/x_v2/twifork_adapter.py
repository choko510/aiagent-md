"""R2 TwiFork (twifork==2.5.0 / twikit) production adapter implementing XProviderPort."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal, cast

import httpx
import twikit
from aiagent_core.logging import register_secret
from twikit import errors as twikit_errors

from aiagent_connectors.x_v2.contracts import (
    WRITE_CAPABILITIES,
    XCapability,
    XConnectionState,
    XConnectionStatus,
    XCoverageReport,
    XErrorCode,
    XExecutionContext,
    XMediaItem,
    XPostObservation,
    XProviderError,
    XProviderId,
    XPublicMetrics,
    XQueryResult,
    XReferencedPost,
    XResearchQuery,
    XTrendItem,
    XUserProfile,
    build_evidence_refs,
    dedupe_posts_preserving_relations,
    filter_posts_utc_half_open,
    is_valid_x_snowflake_id,
    parse_utc_iso,
)
from aiagent_connectors.x_v2.sentinel_transport import (
    SentinelEgressPolicy,
    SentinelHttpxTransport,
    SentinelPermitContext,
)

TWIFORK_VERSION = "2.5.0"

CookieProvider = Callable[[XExecutionContext], Awaitable[dict[str, str]] | dict[str, str]]
InnerTransportFactory = Callable[[], httpx.AsyncBaseTransport]

_READ_CAPABILITIES: frozenset[XCapability] = frozenset(
    {
        XCapability.SESSION_VERIFY,
        XCapability.SEARCH_POSTS,
        XCapability.GET_POST,
        XCapability.GET_USER,
        XCapability.SEARCH_USERS,
        XCapability.GET_USER_TIMELINE,
        XCapability.GET_REPLIES,
        XCapability.GET_QUOTES,
        XCapability.GET_TRENDS,
        XCapability.GET_HOME_TIMELINE,
        XCapability.GET_BOOKMARKS,
        XCapability.GET_LISTS,
        XCapability.GET_COMMUNITIES,
        XCapability.GET_NOTIFICATIONS,
    }
)

_TREND_CATEGORIES: frozenset[str] = frozenset({"trending", "for-you", "news", "sports", "entertainment"})
_NOTIFICATION_TYPES: frozenset[str] = frozenset({"All", "Verified", "Mentions"})
_TREND_VOLUME_RE = re.compile(r"([\d,.]+)\s*([KkMm])?")


def _sanitize_error_message(message: str, cookies: dict[str, str] | None = None) -> str:
    """Redact any cookie secret values before constructing error messages."""
    sanitized = message
    if cookies:
        for key in ("auth_token", "ct0"):
            secret = cookies.get(key)
            if secret and len(secret) >= 4:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        for val in cookies.values():
            if isinstance(val, str) and len(val) >= 8 and val in sanitized:
                sanitized = sanitized.replace(val, "[REDACTED]")
    sanitized = re.sub(
        r"(?i)(auth_token|ct0)\s*[=:]\s*['\"]?[^\s;,'\"]+['\"]?",
        r"\1=[REDACTED]",
        sanitized,
    )
    return sanitized


def _safe_int(value: Any) -> int | None:
    """Parse an integer safely without ever fabricating 0 for missing/invalid values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            return None
        try:
            return int(cleaned)
        except ValueError:
            return None
    return None


def _parse_trend_volume(raw: Any) -> int | None:
    """Parse TwiFork trend meta_description (e.g. '12.5K posts') into an integer volume."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, str):
        return None
    match = _TREND_VOLUME_RE.search(raw)
    if not match:
        return None
    num_str = match.group(1).replace(",", "")
    suffix = (match.group(2) or "").upper()
    try:
        base = float(num_str)
    except ValueError:
        return None
    if suffix == "K":
        return int(base * 1_000)
    if suffix == "M":
        return int(base * 1_000_000)
    return int(base)


def _normalize_timestamp(raw: Any) -> str | None:
    """Convert Twitter/ISO/datetime timestamps into canonical UTC ISO-8601 strings."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            dt_rfc = datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y")
            return dt_rfc.astimezone(UTC).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
        try:
            dt_iso = parse_utc_iso(s)
            if dt_iso is not None:
                return dt_iso.isoformat().replace("+00:00", "Z")
        except ValueError:
            return None
    return None


def _safe_attr(obj: Any, attr: str, default: Any = None) -> Any:
    """Read an attribute/property from a twikit object without propagating KeyError/AttributeError."""
    try:
        return getattr(obj, attr)
    except (AttributeError, KeyError, TypeError):
        return default


def _normalize_media_item(media_obj: Any) -> XMediaItem:
    """Normalize a twikit Media/Photo/Video/AnimatedGif object safely."""
    raw_id = _safe_attr(media_obj, "id")
    media_id = str(raw_id) if raw_id is not None and str(raw_id) != "" else None

    raw_type = str(_safe_attr(media_obj, "type") or "").lower()
    if raw_type in {"photo", "video", "animated_gif"}:
        media_type = cast(Literal["photo", "video", "animated_gif", "unknown"], raw_type)
    else:
        media_type = "unknown"

    media_url = _safe_attr(media_obj, "media_url")
    url = media_url or _safe_attr(media_obj, "url")
    preview_url = media_url

    raw_data = _safe_attr(media_obj, "_data")
    alt_text = _safe_attr(media_obj, "alt_text")
    if alt_text is None and isinstance(raw_data, dict):
        alt_text = raw_data.get("ext_alt_text")

    width = _safe_int(_safe_attr(media_obj, "width"))
    height = _safe_int(_safe_attr(media_obj, "height"))
    duration_ms = _safe_int(_safe_attr(media_obj, "duration_millis"))

    return XMediaItem(
        media_id=media_id,
        media_type=media_type,
        url=str(url) if url else None,
        preview_url=str(preview_url) if preview_url else None,
        alt_text=str(alt_text) if isinstance(alt_text, str) and alt_text else None,
        width=width,
        height=height,
        duration_ms=duration_ms,
    )


def _normalize_tweet(
    tweet: Any,
    *,
    retrieved_at: str,
    provider_version: str,
    source_query_kind: str,
) -> XPostObservation:
    """Normalize a twikit.Tweet into canonical XPostObservation."""
    raw_post_id = _safe_attr(tweet, "id")
    post_id = str(raw_post_id) if raw_post_id is not None else ""
    if not is_valid_x_snowflake_id(post_id):
        raise ValueError(f"Invalid or missing tweet id: {raw_post_id!r}")

    legacy = _safe_attr(tweet, "_legacy")
    legacy_dict: dict[str, Any] = legacy if isinstance(legacy, dict) else {}

    user_obj = _safe_attr(tweet, "user")
    raw_author_id = _safe_attr(user_obj, "id") if user_obj is not None else None
    if not raw_author_id:
        raw_author_id = legacy_dict.get("user_id_str")
    author_user_id = str(raw_author_id) if raw_author_id is not None else ""
    if not is_valid_x_snowflake_id(author_user_id):
        raise ValueError(f"Invalid or missing author_user_id for tweet {post_id}: {raw_author_id!r}")

    author_username_raw = _safe_attr(user_obj, "screen_name") if user_obj is not None else None
    author_username = str(author_username_raw) if author_username_raw else None
    author_display_name_raw = _safe_attr(user_obj, "name") if user_obj is not None else None
    author_display_name = str(author_display_name_raw) if author_display_name_raw else None

    missing: list[str] = []

    # Prefer full_text over potentially truncated text.
    text_val = _safe_attr(tweet, "full_text")
    if text_val is None:
        text_val = _safe_attr(tweet, "text")
    text = str(text_val) if text_val is not None else None
    if text is None:
        missing.append("text")

    created_at = _normalize_timestamp(_safe_attr(tweet, "created_at"))
    if created_at is None:
        missing.append("created_at")

    conv_raw = legacy_dict.get("conversation_id_str")
    if conv_raw is None:
        conv_raw = _safe_attr(tweet, "conversation_id")
    conversation_id = str(conv_raw) if conv_raw is not None and is_valid_x_snowflake_id(str(conv_raw)) else None

    # Extract reply / quote / repost edges.
    refs: list[XReferencedPost] = []
    seen_ref_keys: set[tuple[str, str]] = set()

    def _add_ref(
        relation: Literal["replied_to", "quoted", "reposted"],
        ref_post_id: Any,
        ref_author_id: Any = None,
    ) -> None:
        if ref_post_id is None:
            return
        pid_str = str(ref_post_id)
        if not is_valid_x_snowflake_id(pid_str):
            return
        key = (relation, pid_str)
        if key in seen_ref_keys:
            return
        seen_ref_keys.add(key)
        aid_str = (
            str(ref_author_id) if ref_author_id is not None and is_valid_x_snowflake_id(str(ref_author_id)) else None
        )
        refs.append(
            XReferencedPost(
                relation=relation,
                post_id=pid_str,
                author_user_id=aid_str,
                source_url=f"https://x.com/i/web/status/{pid_str}",
            )
        )

    _add_ref(
        "replied_to",
        _safe_attr(tweet, "in_reply_to"),
        legacy_dict.get("in_reply_to_user_id_str"),
    )

    quoted_tweet = _safe_attr(tweet, "quote")
    quoted_id = _safe_attr(tweet, "quoted_status_id")
    if quoted_id is None and quoted_tweet is not None:
        quoted_id = _safe_attr(quoted_tweet, "id")
    quoted_author_id = _safe_attr(_safe_attr(quoted_tweet, "user"), "id") if quoted_tweet is not None else None
    _add_ref("quoted", quoted_id, quoted_author_id)

    retweeted_tweet = _safe_attr(tweet, "retweeted_tweet")
    if retweeted_tweet is not None:
        rt_id = _safe_attr(retweeted_tweet, "id")
        rt_author_id = _safe_attr(_safe_attr(retweeted_tweet, "user"), "id")
        _add_ref("reposted", rt_id, rt_author_id)

    # Media normalization.
    raw_media = _safe_attr(tweet, "media")
    media_items: list[XMediaItem] = []
    if isinstance(raw_media, (list, tuple)):
        for m in raw_media:
            media_items.append(_normalize_media_item(m))

    # Metrics: never fabricate 0 for missing metrics; record missing fields explicitly.
    reply_count = _safe_int(_safe_attr(tweet, "reply_count"))
    repost_count = _safe_int(_safe_attr(tweet, "retweet_count"))
    like_count = _safe_int(_safe_attr(tweet, "favorite_count"))
    quote_count = _safe_int(_safe_attr(tweet, "quote_count"))
    bookmark_count = _safe_int(_safe_attr(tweet, "bookmark_count"))
    view_count = _safe_int(_safe_attr(tweet, "view_count"))

    metric_fields = {
        "reply_count": reply_count,
        "repost_count": repost_count,
        "like_count": like_count,
        "quote_count": quote_count,
        "bookmark_count": bookmark_count,
        "view_count": view_count,
    }
    for field_name, field_val in metric_fields.items():
        if field_val is None:
            missing.append(f"metrics.{field_name}")

    lang_raw = _safe_attr(tweet, "lang")
    lang = str(lang_raw) if isinstance(lang_raw, str) and lang_raw else None
    if lang is None:
        missing.append("lang")

    source_url = (
        f"https://x.com/{author_username}/status/{post_id}"
        if author_username
        else f"https://x.com/i/web/status/{post_id}"
    )

    return XPostObservation(
        post_id=post_id,
        author_user_id=author_user_id,
        author_username=author_username,
        author_display_name=author_display_name,
        text=text,
        created_at=created_at,
        retrieved_at=retrieved_at,
        source_url=source_url,
        conversation_id=conversation_id,
        referenced_posts=tuple(refs),
        media=tuple(media_items),
        metrics=XPublicMetrics(
            reply_count=reply_count,
            repost_count=repost_count,
            like_count=like_count,
            quote_count=quote_count,
            bookmark_count=bookmark_count,
            view_count=view_count,
        ),
        lang=lang,
        provider_id="twifork",
        provider_version=provider_version,
        missing_fields=tuple(missing),
        provenance={"untrusted_input": True, "source_query_kind": source_query_kind},
    )


def _normalize_user(user: Any, *, provider_version: str) -> XUserProfile:
    """Normalize a twikit.User into canonical XUserProfile."""
    raw_id = _safe_attr(user, "id")
    user_id = str(raw_id) if raw_id is not None else ""
    if not is_valid_x_snowflake_id(user_id):
        raise ValueError(f"Invalid or missing user_id: {raw_id!r}")

    missing: list[str] = []
    username = _safe_attr(user, "screen_name") or None
    if username is None:
        missing.append("username")
    display_name = _safe_attr(user, "name") or None
    if display_name is None:
        missing.append("display_name")
    description = _safe_attr(user, "description")
    if description is None:
        missing.append("description")
    created_at = _normalize_timestamp(_safe_attr(user, "created_at"))
    if created_at is None:
        missing.append("created_at")

    followers_count = _safe_int(_safe_attr(user, "followers_count"))
    following_count = _safe_int(_safe_attr(user, "following_count"))
    statuses_count = _safe_int(_safe_attr(user, "statuses_count"))

    verified_raw = _safe_attr(user, "verified")
    is_blue = _safe_attr(user, "is_blue_verified")
    verified: bool | None
    if isinstance(verified_raw, bool) or isinstance(is_blue, bool):
        verified = bool(verified_raw) or bool(is_blue)
    else:
        verified = None

    protected_raw = _safe_attr(user, "protected")
    protected = protected_raw if isinstance(protected_raw, bool) else None

    profile_image_url = _safe_attr(user, "profile_image_url") or None

    return XUserProfile(
        user_id=user_id,
        username=str(username) if username is not None else None,
        display_name=str(display_name) if display_name is not None else None,
        description=str(description) if description is not None else None,
        created_at=created_at,
        followers_count=followers_count,
        following_count=following_count,
        statuses_count=statuses_count,
        verified=verified,
        protected=protected,
        profile_image_url=str(profile_image_url) if profile_image_url is not None else None,
        provider_id="twifork",
        provider_version=provider_version,
        missing_fields=tuple(missing),
    )


def _normalize_trend(trend: Any, *, provider_version: str) -> XTrendItem:
    """Normalize a twikit.Trend into canonical XTrendItem."""
    name = str(_safe_attr(trend, "name") or "").strip()
    if not name:
        raise ValueError("Trend item is missing name")
    volume = _parse_trend_volume(_safe_attr(trend, "tweets_count"))
    category = _safe_attr(trend, "domain_context")
    return XTrendItem(
        name=name,
        query=name,
        post_volume=volume,
        category=str(category) if category else None,
        provider_id="twifork",
        provider_version=provider_version,
    )


def classify_twifork_error(
    exc: BaseException,
    *,
    capability: XCapability | None = None,
    cookies: dict[str, str] | None = None,
) -> XProviderError:
    """Map twikit / httpx / parsing exceptions into normalized XProviderError without leaking secrets."""
    if isinstance(exc, asyncio.CancelledError):
        return XProviderError(
            XErrorCode.CANCELLED,
            "TwiFork execution cancelled",
            provider_id="twifork",
            capability=capability,
        )

    if isinstance(exc, XProviderError):
        clean_msg = _sanitize_error_message(exc.message, cookies)
        if (
            clean_msg == exc.message
            and exc.provider_id is not None
            and (capability is None or exc.capability is not None)
        ):
            return exc
        return XProviderError(
            exc.code,
            clean_msg,
            provider_id=exc.provider_id or "twifork",
            capability=exc.capability or capability,
            http_status=exc.http_status,
            rate_limit_reset=exc.rate_limit_reset,
            retryable=exc.retryable,
            partial_result=exc.partial_result,
        )

    raw_msg = _sanitize_error_message(str(exc) or exc.__class__.__name__, cookies)

    if isinstance(exc, twikit_errors.AccountSuspended):
        return XProviderError(
            XErrorCode.ACCOUNT_SUSPENDED,
            f"TwiFork account suspended: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=403,
        )
    if isinstance(exc, (twikit_errors.AccountLocked, twikit_errors.UnlockUnavailable)):
        return XProviderError(
            XErrorCode.ACCOUNT_LOCKED,
            f"TwiFork account locked: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=403,
        )
    if isinstance(exc, twikit_errors.TooManyRequests):
        reset_val = _safe_int(getattr(exc, "rate_limit_reset", None))
        return XProviderError(
            XErrorCode.RATE_LIMITED,
            f"TwiFork rate limited: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=429,
            rate_limit_reset=reset_val,
            retryable=True,
        )
    if isinstance(exc, twikit_errors.Unauthorized):
        return XProviderError(
            XErrorCode.AUTH_EXPIRED,
            f"TwiFork authentication expired: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=401,
        )
    if isinstance(exc, (twikit_errors.InvalidSession, twikit_errors.LoginRetired)):
        return XProviderError(
            XErrorCode.NEEDS_REAUTH,
            f"TwiFork session requires re-authentication: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=401,
        )
    if isinstance(exc, twikit_errors.Forbidden):
        return XProviderError(
            XErrorCode.FORBIDDEN,
            f"TwiFork forbidden: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=403,
        )
    if isinstance(
        exc,
        (
            twikit_errors.NotFound,
            twikit_errors.TweetNotAvailable,
            twikit_errors.UserNotFound,
            twikit_errors.UserUnavailable,
        ),
    ):
        return XProviderError(
            XErrorCode.NOT_FOUND,
            f"TwiFork resource not found: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=404,
        )
    if isinstance(exc, (twikit_errors.RequestTimeout, httpx.TimeoutException, TimeoutError)):
        return XProviderError(
            XErrorCode.TIMEOUT,
            f"TwiFork request timed out: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=408,
            retryable=True,
        )
    if isinstance(exc, twikit_errors.ServerError):
        return XProviderError(
            XErrorCode.UPSTREAM_ERROR,
            f"TwiFork upstream server error: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            http_status=500,
            retryable=True,
        )
    if isinstance(exc, twikit_errors.ClientTransactionError):
        return XProviderError(
            XErrorCode.PROVIDER_CHANGED,
            f"TwiFork client transaction handshake failed: {raw_msg}",
            provider_id="twifork",
            capability=capability,
        )
    if isinstance(exc, twikit_errors.TwitterException):
        msg_l = raw_msg.lower()
        if "challenge" in msg_l or "captcha" in msg_l or "cloudflare" in msg_l:
            return XProviderError(
                XErrorCode.CHALLENGE_OR_CAPTCHA,
                f"TwiFork challenge or captcha required: {raw_msg}",
                provider_id="twifork",
                capability=capability,
                http_status=403,
            )
        if re.search(r"(?<!\d)429(?!\d)", msg_l) or "rate limit" in msg_l or "too many requests" in msg_l:
            return XProviderError(
                XErrorCode.RATE_LIMITED,
                f"TwiFork rate limited: {raw_msg}",
                provider_id="twifork",
                capability=capability,
                http_status=429,
                retryable=True,
            )
        if re.search(r"(?<!\d)403(?!\d)", msg_l) or "forbidden" in msg_l:
            return XProviderError(
                XErrorCode.FORBIDDEN,
                f"TwiFork forbidden: {raw_msg}",
                provider_id="twifork",
                capability=capability,
                http_status=403,
            )
        return XProviderError(
            XErrorCode.UPSTREAM_ERROR,
            f"TwiFork upstream error: {raw_msg}",
            provider_id="twifork",
            capability=capability,
        )
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return XProviderError(
            XErrorCode.PARSE_ERROR,
            f"TwiFork response parse error: {raw_msg}",
            provider_id="twifork",
            capability=capability,
        )
    if isinstance(exc, (KeyError, TypeError, AttributeError)):
        return XProviderError(
            XErrorCode.PROVIDER_CHANGED,
            f"TwiFork response schema drift: {raw_msg}",
            provider_id="twifork",
            capability=capability,
        )
    if isinstance(exc, httpx.HTTPError):
        return XProviderError(
            XErrorCode.UPSTREAM_ERROR,
            f"TwiFork HTTP transport error: {raw_msg}",
            provider_id="twifork",
            capability=capability,
            retryable=True,
        )
    return XProviderError(
        XErrorCode.UPSTREAM_ERROR,
        f"TwiFork unexpected error: {raw_msg}",
        provider_id="twifork",
        capability=capability,
    )


class TwiForkProvider:
    """Production TwiFork (twifork==2.5.0) adapter implementing XProviderPort."""

    def __init__(
        self,
        *,
        cookie_provider: CookieProvider,
        egress_policy: SentinelEgressPolicy,
        inner_transport_factory: InnerTransportFactory | None = None,
        language: str = "ja",
        enable_write_capabilities: bool = False,
        provider_version: str = TWIFORK_VERSION,
        lease_acquirer: Callable[[XExecutionContext, str], Any] | None = None,
        lease_validator: Callable[[Any, str, XExecutionContext], None] | None = None,
    ) -> None:
        self._cookie_provider = cookie_provider
        self._egress_policy = egress_policy
        self._inner_transport_factory: InnerTransportFactory = inner_transport_factory or httpx.AsyncHTTPTransport
        self._language = language
        self._enable_write_capabilities = enable_write_capabilities
        self._version = provider_version
        self._lease_acquirer = lease_acquirer
        self._lease_validator = lease_validator

    def _call_lease_validator(self, lease: Any, purpose: str, ctx: XExecutionContext, req: Any) -> None:
        validator: Any = self._lease_validator
        if validator is None:
            return
        req_host = (getattr(getattr(req, "url", None), "host", None) or "").lower() or None
        try:
            validator(lease, purpose, ctx, host=req_host)
        except TypeError:
            validator(lease, purpose, ctx)

    @property
    def provider_id(self) -> XProviderId:
        return "twifork"

    @property
    def provider_version(self) -> str:
        return self._version

    @property
    def requires_written_permission(self) -> bool:
        return True

    def supported_capabilities(self) -> frozenset[XCapability]:
        if self._enable_write_capabilities:
            return _READ_CAPABILITIES | WRITE_CAPABILITIES
        return _READ_CAPABILITIES

    async def _load_cookies(self, ctx: XExecutionContext, *, capability: XCapability) -> dict[str, str]:
        raw = self._cookie_provider(ctx)
        if inspect.isawaitable(raw):
            raw = await raw
        if not isinstance(raw, dict):
            raise XProviderError(
                XErrorCode.LOGIN_REQUIRED,
                "TwiFork session cookies are missing",
                provider_id="twifork",
                capability=capability,
            )
        cookies = {str(k): str(v) for k, v in raw.items() if v is not None}
        if not cookies.get("auth_token") or not cookies.get("ct0"):
            raise XProviderError(
                XErrorCode.LOGIN_REQUIRED,
                "TwiFork session requires non-empty auth_token and ct0 cookies",
                provider_id="twifork",
                capability=capability,
            )
        register_secret(cookies["auth_token"])
        register_secret(cookies["ct0"])
        return cookies

    @staticmethod
    def _make_permit_ctx(
        ctx: XExecutionContext,
        *,
        credential_version: int = 1,
        credential_ref: str | None = None,
        is_write: bool = False,
    ) -> SentinelPermitContext:
        return SentinelPermitContext(
            tenant_id=ctx.tenant_id,
            owner_id=ctx.owner_id,
            workspace_id=ctx.workspace_id,
            provider_id="twifork",
            principal_kind=ctx.principal_kind,
            run_id=ctx.run_id,
            task_id=ctx.task_id,
            run_lease_epoch=ctx.run_lease_epoch,
            goal_revision=ctx.goal_revision,
            subscription_id=ctx.subscription_id,
            subscription_generation=ctx.subscription_generation,
            handoff_id=ctx.handoff_id,
            handoff_claim_token=ctx.handoff_claim_token,
            handoff_claim_generation=ctx.handoff_claim_generation,
            credential_ref=credential_ref or ctx.credential_ref,
            credential_version=credential_version,
            permission_revision=ctx.permission_revision,
            purpose=ctx.purpose,
            approval_id=ctx.approval_id,
            approved_payload_sha256=ctx.approved_payload_sha256,
            is_write=is_write,
        )

    def _build_client(
        self,
        ctx: XExecutionContext,
        cookies: dict[str, str],
        *,
        pre_send_validator: Callable[[httpx.Request], Any] | None = None,
        permit_ctx: SentinelPermitContext | None = None,
    ) -> twikit.Client:
        """Create a Sentinel-bound twikit.Client with in-memory cookies and forbidden features disabled."""
        inner_transport = self._inner_transport_factory()
        sentinel_transport = SentinelHttpxTransport(
            inner_transport,
            self._egress_policy,
            provider_id="twifork",
            tenant_id=ctx.tenant_id,
            pre_send_validator=pre_send_validator,
            permit_ctx=permit_ctx,
        )
        client = twikit.Client(
            language=self._language,
            transport=sentinel_transport,
            impersonate=None,
            captcha_solver=None,
        )
        client.set_cookies(cookies, clear_cookies=True)
        return client

    async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
        """Verify in-memory TwiFork session cookies against X without leaking secrets."""
        ctx.check_run_fence()
        if ctx.is_cancelled():
            raise XProviderError(
                XErrorCode.CANCELLED,
                "Session verification cancelled",
                provider_id="twifork",
                capability=XCapability.SESSION_VERIFY,
            )

        async def _run_verify(
            cookies: dict[str, str],
            *,
            pre_send_validator: Callable[[httpx.Request], Any] | None,
            permit_ctx: SentinelPermitContext,
        ) -> XConnectionStatus:
            from twikit.client.client import TOKEN as _TWIFORK_BEARER_TOKEN

            inner = (
                self._inner_transport_factory()
                if self._inner_transport_factory is not None
                else httpx.AsyncHTTPTransport()
            )
            transport = SentinelHttpxTransport(
                inner,
                self._egress_policy,
                provider_id="twifork",
                tenant_id=ctx.tenant_id,
                pre_send_validator=pre_send_validator,
                permit_ctx=permit_ctx,
            )
            headers = {
                "Accept": "application/json",
                "authorization": f"Bearer {_TWIFORK_BEARER_TOKEN}",
                "x-csrf-token": cookies.get("ct0", ""),
                "x-twitter-auth-type": "OAuth2Session",
                "x-twitter-active-user": "yes",
            }
            async with httpx.AsyncClient(transport=transport, cookies=cookies, timeout=15.0) as client:
                try:
                    resp = await client.get(
                        "https://x.com/i/api/1.1/account/verify_credentials.json",
                        headers=headers,
                    )
                except BaseException as exc:
                    mapped = classify_twifork_error(exc, capability=XCapability.SESSION_VERIFY, cookies=cookies)
                    if mapped.code in {
                        XErrorCode.SENTINEL_DENIED,
                        XErrorCode.STALE_RUN_FENCE,
                        XErrorCode.CANCELLED,
                    }:
                        raise mapped from exc
                    if mapped.code in {
                        XErrorCode.AUTH_EXPIRED,
                        XErrorCode.NEEDS_REAUTH,
                        XErrorCode.ACCOUNT_LOCKED,
                        XErrorCode.LOGIN_REQUIRED,
                    }:
                        return XConnectionStatus(
                            provider_id="twifork",
                            state=XConnectionState.NEEDS_REAUTH,
                            reason_code=mapped.code.value,
                        )
                    if mapped.code in {XErrorCode.ACCOUNT_SUSPENDED, XErrorCode.FORBIDDEN}:
                        return XConnectionStatus(
                            provider_id="twifork",
                            state=XConnectionState.BLOCKED_POLICY,
                            reason_code=mapped.code.value,
                        )
                    raise mapped from exc
            ctx.check_run_fence()
            if resp.status_code == 401:
                return XConnectionStatus(
                    provider_id="twifork",
                    state=XConnectionState.NEEDS_REAUTH,
                    reason_code=XErrorCode.AUTH_EXPIRED.value,
                )
            if resp.status_code == 403:
                return XConnectionStatus(
                    provider_id="twifork",
                    state=XConnectionState.BLOCKED_POLICY,
                    reason_code=XErrorCode.FORBIDDEN.value,
                )
            if resp.status_code != 200:
                return XConnectionStatus(
                    provider_id="twifork",
                    state=XConnectionState.NEEDS_REAUTH,
                    reason_code=f"http_{resp.status_code}",
                )
            try:
                payload = resp.json()
            except Exception:
                return XConnectionStatus(
                    provider_id="twifork",
                    state=XConnectionState.NEEDS_REAUTH,
                    reason_code="invalid_verify_payload",
                )
            if not isinstance(payload, dict):
                return XConnectionStatus(
                    provider_id="twifork",
                    state=XConnectionState.NEEDS_REAUTH,
                    reason_code="invalid_verify_payload",
                )
            raw_id = payload.get("id_str") or payload.get("id")
            account_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None
            raw_uname = payload.get("screen_name") or payload.get("username")
            username = str(raw_uname).strip() if raw_uname is not None and str(raw_uname).strip() else None
            if not account_id or not is_valid_x_snowflake_id(account_id):
                return XConnectionStatus(
                    provider_id="twifork",
                    state=XConnectionState.NEEDS_REAUTH,
                    reason_code="missing_connected_account_id",
                )
            write_enabled = bool(self._enable_write_capabilities and ctx.write_scope_granted)
            state = XConnectionState.CONNECTED_READ_WRITE if write_enabled else XConnectionState.CONNECTED_READ_ONLY
            return XConnectionStatus(
                provider_id="twifork",
                state=state,
                connected_account_id=account_id,
                connected_username=username,
                read_enabled=True,
                write_enabled=write_enabled,
                last_validated_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            )

        # R18-02: Hold formal XCredentialLease across verify_session and bind SentinelPermitContext.
        if self._lease_acquirer is not None:
            try:
                async with self._lease_acquirer(ctx, "verify") as active_lease:
                    raw_cookies = active_lease.get_cookies()
                    cookies = {str(k): str(v) for k, v in raw_cookies.items() if v is not None}
                    if not cookies.get("auth_token") or not cookies.get("ct0"):
                        return XConnectionStatus(
                            provider_id="twifork",
                            state=XConnectionState.LOGIN_REQUIRED,
                            reason_code=XErrorCode.LOGIN_REQUIRED.value,
                        )
                    register_secret(cookies["auth_token"])
                    register_secret(cookies["ct0"])

                    def _pre_send_verify(_req: httpx.Request) -> None:
                        ctx.check_run_fence()
                        if ctx.is_cancelled():
                            raise XProviderError(
                                XErrorCode.CANCELLED,
                                "Session verification cancelled before outbound HTTP send",
                                provider_id="twifork",
                                capability=XCapability.SESSION_VERIFY,
                            )
                        if self._lease_validator is not None:
                            self._call_lease_validator(active_lease, ctx.purpose or "chat", ctx, _req)
                        elif (
                            getattr(active_lease, "is_released", False)
                            or getattr(active_lease, "is_revoked", False)
                            or getattr(active_lease, "is_expired", False)
                        ):
                            raise XProviderError(
                                XErrorCode.LOGIN_REQUIRED,
                                "Credential lease released, revoked, or expired before session verification send",
                                provider_id="twifork",
                                capability=XCapability.SESSION_VERIFY,
                            )

                    cred_ver = int(getattr(active_lease, "credential_version", 1))
                    cred_ref = getattr(active_lease, "credential_ref", None) or ctx.credential_ref
                    p_ctx = self._make_permit_ctx(
                        ctx, credential_version=cred_ver, credential_ref=cred_ref, is_write=False
                    )
                    return await _run_verify(cookies, pre_send_validator=_pre_send_verify, permit_ctx=p_ctx)
            except XProviderError as exc:
                if exc.code == XErrorCode.LOGIN_REQUIRED:
                    return XConnectionStatus(
                        provider_id="twifork",
                        state=XConnectionState.LOGIN_REQUIRED,
                        reason_code=XErrorCode.LOGIN_REQUIRED.value,
                    )
                raise

        try:
            cookies = await self._load_cookies(ctx, capability=XCapability.SESSION_VERIFY)
        except XProviderError as exc:
            if exc.code == XErrorCode.LOGIN_REQUIRED:
                return XConnectionStatus(
                    provider_id="twifork",
                    state=XConnectionState.LOGIN_REQUIRED,
                    reason_code=XErrorCode.LOGIN_REQUIRED.value,
                )
            raise

        p_ctx = self._make_permit_ctx(ctx, credential_version=1, credential_ref=ctx.credential_ref, is_write=False)

        def _fallback_pre_send(_req: httpx.Request) -> None:
            ctx.check_run_fence()
            if ctx.is_cancelled():
                raise XProviderError(
                    XErrorCode.CANCELLED,
                    "Session verification cancelled before outbound HTTP send",
                    provider_id="twifork",
                    capability=XCapability.SESSION_VERIFY,
                )

        return await _run_verify(
            cookies,
            pre_send_validator=_fallback_pre_send,
            permit_ctx=p_ctx,
        )

    def _finalize_post_result(
        self,
        raw_posts: list[XPostObservation],
        *,
        query: XResearchQuery,
        pages_read: int,
        next_cursor: str | None,
        source_query_kind: str,
        truncated_reason: str | None = None,
        warnings: list[str] | None = None,
        users: tuple[XUserProfile, ...] = (),
        override_returned_count: int | None = None,
    ) -> XQueryResult:
        deduped, deduped_count = dedupe_posts_preserving_relations(raw_posts)
        filtered, _ = filter_posts_utc_half_open(deduped, start_time=query.start_time, end_time=query.end_time)
        capped = filtered[: query.budget.max_posts]

        final_reason = truncated_reason
        if final_reason is None:
            if len(filtered) > len(capped):
                final_reason = "max_posts_reached"
            elif pages_read >= query.budget.max_pages and next_cursor is not None:
                final_reason = "max_pages_reached"
            elif next_cursor is not None:
                final_reason = "more_pages_available"

        is_partial = final_reason is not None
        is_complete = not is_partial
        returned_count = override_returned_count if override_returned_count is not None else len(capped)

        coverage = XCoverageReport(
            time_from=query.start_time,
            time_to=query.end_time,
            complete=is_complete,
            partial=is_partial,
            returned_count=returned_count,
            deduped_count=deduped_count,
            pages_read=pages_read,
            truncated_reason=final_reason,
            next_cursor=next_cursor,
            provider_id="twifork",
            provider_version=self._version,
            source_query_kind=source_query_kind,
        )
        return XQueryResult(
            posts=capped,
            users=users,
            coverage=coverage,
            evidence_refs=build_evidence_refs(capped),
            warnings=tuple(warnings or ()),
        )

    def _should_keep_post(self, post: XPostObservation, query: XResearchQuery) -> bool:
        if query.exclude_replies and any(r.relation == "replied_to" for r in post.referenced_posts):
            return False
        return not (query.exclude_reposts and any(r.relation == "reposted" for r in post.referenced_posts))

    async def _paginate_tweet_results(
        self,
        fetch_first: Callable[[], Awaitable[Any]],
        *,
        query: XResearchQuery,
        ctx: XExecutionContext,
        cookies: dict[str, str],
        source_query_kind: str,
    ) -> XQueryResult:
        """Paginate a twikit Result[Tweet] with budget, fence, cancellation, loop detection, and partial results."""
        collected: list[XPostObservation] = []
        pages_read = 0
        next_cursor: str | None = query.cursor
        seen_cursors: set[str] = set()
        if query.cursor:
            seen_cursors.add(query.cursor)
        warnings: list[str] = []
        current_result: Any = None
        retrieved_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        while pages_read < query.budget.max_pages and len(collected) < query.budget.max_posts:
            ctx.check_run_fence()
            if ctx.is_cancelled():
                if collected:
                    return self._finalize_post_result(
                        collected,
                        query=query,
                        pages_read=pages_read,
                        next_cursor=next_cursor,
                        source_query_kind=source_query_kind,
                        truncated_reason="cancelled",
                        warnings=warnings,
                    )
                raise XProviderError(
                    XErrorCode.CANCELLED,
                    "TwiFork execution cancelled",
                    provider_id="twifork",
                    capability=query.capability,
                )

            try:
                if current_result is None:
                    page = await fetch_first()
                else:
                    page = await current_result.next()
            except BaseException as exc:
                mapped = classify_twifork_error(exc, capability=query.capability, cookies=cookies)
                if collected:
                    partial = self._finalize_post_result(
                        collected,
                        query=query,
                        pages_read=pages_read,
                        next_cursor=next_cursor,
                        source_query_kind=source_query_kind,
                        truncated_reason=f"upstream_error:{mapped.code.value}",
                        warnings=warnings,
                    )
                    raise XProviderError(
                        mapped.code,
                        mapped.message,
                        provider_id="twifork",
                        capability=query.capability,
                        http_status=mapped.http_status,
                        rate_limit_reset=mapped.rate_limit_reset,
                        retryable=mapped.retryable,
                        partial_result=partial,
                    ) from exc
                raise mapped from exc

            pages_read += 1
            current_result = page
            items = list(page) if page is not None else []
            for raw_tweet in items:
                try:
                    obs = _normalize_tweet(
                        raw_tweet,
                        retrieved_at=retrieved_at,
                        provider_version=self._version,
                        source_query_kind=source_query_kind,
                    )
                except BaseException as exc:
                    mapped = classify_twifork_error(exc, capability=query.capability, cookies=cookies)
                    if collected:
                        partial = self._finalize_post_result(
                            collected,
                            query=query,
                            pages_read=pages_read,
                            next_cursor=next_cursor,
                            source_query_kind=source_query_kind,
                            truncated_reason=f"parse_error:{mapped.code.value}",
                            warnings=warnings,
                        )
                        raise XProviderError(
                            mapped.code,
                            mapped.message,
                            provider_id="twifork",
                            capability=query.capability,
                            partial_result=partial,
                        ) from exc
                    raise mapped from exc

                if self._should_keep_post(obs, query):
                    collected.append(obs)

            raw_next = getattr(page, "next_cursor", None)
            next_cursor = str(raw_next) if raw_next else None

            if not items or next_cursor is None:
                break

            if next_cursor in seen_cursors:
                warnings.append("cursor_loop_detected")
                return self._finalize_post_result(
                    collected,
                    query=query,
                    pages_read=pages_read,
                    next_cursor=None,
                    source_query_kind=source_query_kind,
                    truncated_reason="cursor_loop_detected",
                    warnings=warnings,
                )
            seen_cursors.add(next_cursor)

        return self._finalize_post_result(
            collected,
            query=query,
            pages_read=pages_read,
            next_cursor=next_cursor,
            source_query_kind=source_query_kind,
            warnings=warnings,
        )

    async def execute(self, query: XResearchQuery, ctx: XExecutionContext) -> XQueryResult:
        """Execute a normalized XResearchQuery via Sentinel-bound twikit.Client."""
        ctx.check_run_fence()
        if ctx.is_cancelled():
            raise XProviderError(
                XErrorCode.CANCELLED,
                "TwiFork execution cancelled before dispatch",
                provider_id="twifork",
                capability=query.capability,
            )

        if query.capability not in self.supported_capabilities():
            code = (
                XErrorCode.BLOCKED_POLICY
                if query.capability in WRITE_CAPABILITIES
                else XErrorCode.UNSUPPORTED_CAPABILITY
            )
            raise XProviderError(
                code,
                f"TwiFork capability {query.capability.value} is not enabled or supported",
                provider_id="twifork",
                capability=query.capability,
            )

        if query.capability == XCapability.SESSION_VERIFY:
            status = await self.verify_session(ctx)
            connected = status.state in {
                XConnectionState.CONNECTED_READ_ONLY,
                XConnectionState.CONNECTED_READ_WRITE,
            }
            warnings = (status.reason_code,) if status.reason_code else ()
            return XQueryResult(
                coverage=XCoverageReport(
                    complete=connected,
                    partial=not connected,
                    returned_count=0,
                    pages_read=1 if connected else 0,
                    truncated_reason=status.reason_code if not connected else None,
                    provider_id="twifork",
                    provider_version=self._version,
                    source_query_kind="twifork_session_verify",
                ),
                warnings=warnings,
            )

        if self._lease_acquirer is not None:
            lease_scope = "write" if query.capability in WRITE_CAPABILITIES else "read"
            async with self._lease_acquirer(ctx, lease_scope) as active_lease:
                cookies = dict(active_lease.get_cookies())
                if not cookies or not cookies.get("auth_token") or not cookies.get("ct0"):
                    raise XProviderError(
                        XErrorCode.LOGIN_REQUIRED,
                        "TwiFork session cookies (auth_token, ct0) are required",
                        provider_id="twifork",
                        capability=query.capability,
                    )

                def _pre_send(_req: httpx.Request) -> None:
                    ctx.check_run_fence()
                    if ctx.is_cancelled():
                        raise XProviderError(
                            XErrorCode.CANCELLED,
                            "TwiFork execution cancelled before outbound HTTP send",
                            provider_id="twifork",
                            capability=query.capability,
                        )
                    if self._lease_validator is not None:
                        self._call_lease_validator(active_lease, query.purpose, ctx, _req)
                    elif (
                        getattr(active_lease, "is_released", False)
                        or getattr(active_lease, "is_revoked", False)
                        or getattr(active_lease, "is_expired", False)
                    ) or getattr(active_lease, "is_expired", False):
                        raise XProviderError(
                            XErrorCode.LOGIN_REQUIRED,
                            "Credential lease released or expired before outbound HTTP send",
                            provider_id="twifork",
                            capability=query.capability,
                        )

                cred_ver = int(getattr(active_lease, "credential_version", 1)) if active_lease is not None else 1
                cred_ref = getattr(active_lease, "credential_ref", None) if active_lease is not None else None
                p_ctx = self._make_permit_ctx(ctx, credential_version=cred_ver, credential_ref=cred_ref, is_write=False)

                def _pre_send_with_fence(req: httpx.Request) -> None:
                    ctx.check_run_fence()
                    if _pre_send is not None:
                        _pre_send(req)

                client = self._build_client(ctx, cookies, pre_send_validator=_pre_send_with_fence, permit_ctx=p_ctx)
                try:
                    return await self._dispatch_read(client, query, ctx, cookies)
                except XProviderError:
                    raise
                except BaseException as exc:
                    raise classify_twifork_error(exc, capability=query.capability, cookies=cookies) from exc
                finally:
                    await client.http.aclose()

        cookies = await self._load_cookies(ctx, capability=query.capability)
        client = self._build_client(ctx, cookies)
        try:
            return await self._dispatch_read(client, query, ctx, cookies)
        except XProviderError:
            raise
        except BaseException as exc:
            raise classify_twifork_error(exc, capability=query.capability, cookies=cookies) from exc
        finally:
            await client.http.aclose()

    async def _dispatch_read(
        self,
        client: twikit.Client,
        query: XResearchQuery,
        ctx: XExecutionContext,
        cookies: dict[str, str],
    ) -> XQueryResult:
        cap = query.capability

        if cap == XCapability.SEARCH_POSTS:
            if not query.query:
                raise XProviderError(
                    XErrorCode.PARSE_ERROR,
                    "search_posts requires a non-empty query string",
                    provider_id="twifork",
                    capability=cap,
                )
            search_q = query.query
            product = query.product
            count = min(20, query.budget.max_posts)
            return await self._paginate_tweet_results(
                lambda: client.search_tweet(search_q, product, count=count, cursor=query.cursor),
                query=query,
                ctx=ctx,
                cookies=cookies,
                source_query_kind=f"twifork_search_{product.lower()}",
            )

        if cap == XCapability.GET_POST:
            if not query.post_id:
                raise XProviderError(
                    XErrorCode.PARSE_ERROR,
                    "get_post requires post_id",
                    provider_id="twifork",
                    capability=cap,
                )
            tweet = await client.get_tweet_by_id(query.post_id)
            retrieved_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            obs = _normalize_tweet(
                tweet,
                retrieved_at=retrieved_at,
                provider_version=self._version,
                source_query_kind="twifork_get_post",
            )
            return self._finalize_post_result(
                [obs],
                query=query,
                pages_read=1,
                next_cursor=None,
                source_query_kind="twifork_get_post",
            )

        if cap == XCapability.GET_USER:
            if query.user_id:
                user_obj = await client.get_user_by_id(query.user_id)
            elif query.username:
                user_obj = await client.get_user_by_screen_name(query.username.lstrip("@"))
            else:
                raise XProviderError(
                    XErrorCode.PARSE_ERROR,
                    "get_user requires user_id or username",
                    provider_id="twifork",
                    capability=cap,
                )
            profile = _normalize_user(user_obj, provider_version=self._version)
            return XQueryResult(
                users=(profile,),
                coverage=XCoverageReport(
                    complete=True,
                    partial=False,
                    returned_count=1,
                    pages_read=1,
                    provider_id="twifork",
                    provider_version=self._version,
                    source_query_kind="twifork_get_user",
                ),
            )

        if cap == XCapability.SEARCH_USERS:
            if not query.query:
                raise XProviderError(
                    XErrorCode.PARSE_ERROR,
                    "search_users requires a non-empty query string",
                    provider_id="twifork",
                    capability=cap,
                )
            return await self._execute_search_users(client, query, ctx, cookies)

        if cap == XCapability.GET_USER_TIMELINE:
            target_user_id = query.user_id
            if not target_user_id and query.username:
                resolved = await client.get_user_by_screen_name(query.username.lstrip("@"))
                target_user_id = str(_safe_attr(resolved, "id") or "")
            if not target_user_id:
                raise XProviderError(
                    XErrorCode.PARSE_ERROR,
                    "get_user_timeline requires user_id or username",
                    provider_id="twifork",
                    capability=cap,
                )
            tweet_type: Literal["Tweets", "Replies", "Media", "Likes"] = (
                "Media" if query.product == "Media" else "Tweets"
            )
            count = min(40, query.budget.max_posts)
            uid = target_user_id
            return await self._paginate_tweet_results(
                lambda: client.get_user_tweets(uid, tweet_type, count=count, cursor=query.cursor),
                query=query,
                ctx=ctx,
                cookies=cookies,
                source_query_kind="twifork_user_timeline",
            )

        if cap == XCapability.GET_REPLIES:
            if not query.post_id:
                raise XProviderError(
                    XErrorCode.PARSE_ERROR,
                    "get_replies requires post_id",
                    provider_id="twifork",
                    capability=cap,
                )
            pid = query.post_id

            async def _fetch_replies_first() -> Any:
                root_tweet = await client.get_tweet_by_id(pid, cursor=query.cursor)
                return _safe_attr(root_tweet, "replies")

            return await self._paginate_tweet_results(
                _fetch_replies_first,
                query=query,
                ctx=ctx,
                cookies=cookies,
                source_query_kind="twifork_get_replies",
            )

        if cap == XCapability.GET_QUOTES:
            if not query.post_id:
                raise XProviderError(
                    XErrorCode.PARSE_ERROR,
                    "get_quotes requires post_id",
                    provider_id="twifork",
                    capability=cap,
                )
            quote_query = f"quoted_tweet_id:{query.post_id}"
            count = min(20, query.budget.max_posts)
            return await self._paginate_tweet_results(
                lambda: client.search_tweet(quote_query, "Latest", count=count, cursor=query.cursor),
                query=query,
                ctx=ctx,
                cookies=cookies,
                source_query_kind="twifork_quotes_search_emulated",
            )

        if cap == XCapability.GET_TRENDS:
            raw_cat = (query.query or "trending").strip().lower()
            category = cast(
                Literal["trending", "for-you", "news", "sports", "entertainment"],
                raw_cat if raw_cat in _TREND_CATEGORIES else "trending",
            )
            raw_trends = await client.get_trends(category, count=min(20, query.budget.max_posts), retry=False)
            trends = tuple(_normalize_trend(t, provider_version=self._version) for t in (raw_trends or []))[
                : query.budget.max_posts
            ]
            return XQueryResult(
                trends=trends,
                coverage=XCoverageReport(
                    complete=True,
                    partial=False,
                    returned_count=len(trends),
                    pages_read=1,
                    provider_id="twifork",
                    provider_version=self._version,
                    source_query_kind=f"twifork_trends_{category}",
                ),
            )

        if cap == XCapability.GET_HOME_TIMELINE:
            count = min(20, query.budget.max_posts)
            if query.product == "Latest":
                fetcher = lambda: client.get_latest_timeline(count=count, cursor=query.cursor)  # noqa: E731
            else:
                fetcher = lambda: client.get_timeline(count=count, cursor=query.cursor)  # noqa: E731
            return await self._paginate_tweet_results(
                fetcher,
                query=query,
                ctx=ctx,
                cookies=cookies,
                source_query_kind="twifork_home_timeline",
            )

        if cap == XCapability.GET_BOOKMARKS:
            count = min(20, query.budget.max_posts)
            return await self._paginate_tweet_results(
                lambda: client.get_bookmarks(count=count, cursor=query.cursor),
                query=query,
                ctx=ctx,
                cookies=cookies,
                source_query_kind="twifork_bookmarks",
            )

        if cap == XCapability.GET_LISTS:
            if query.query and is_valid_x_snowflake_id(query.query):
                list_id = query.query
                count = min(20, query.budget.max_posts)
                return await self._paginate_tweet_results(
                    lambda: client.get_list_tweets(list_id, count=count, cursor=query.cursor),
                    query=query,
                    ctx=ctx,
                    cookies=cookies,
                    source_query_kind="twifork_list_tweets",
                )
            return await self._execute_get_lists(client, query, ctx, cookies)

        if cap == XCapability.GET_COMMUNITIES:
            count = min(20, query.budget.max_posts)
            if query.query and is_valid_x_snowflake_id(query.query):
                cid = query.query
                return await self._paginate_tweet_results(
                    lambda: client.get_community_tweets(cid, "Latest", count=count, cursor=query.cursor),
                    query=query,
                    ctx=ctx,
                    cookies=cookies,
                    source_query_kind="twifork_community_tweets",
                )
            return await self._paginate_tweet_results(
                lambda: client.get_communities_timeline(count=count, cursor=query.cursor),
                query=query,
                ctx=ctx,
                cookies=cookies,
                source_query_kind="twifork_communities_timeline",
            )

        if cap == XCapability.GET_NOTIFICATIONS:
            return await self._execute_get_notifications(client, query, ctx, cookies)

        raise XProviderError(
            XErrorCode.UNSUPPORTED_CAPABILITY,
            f"Unsupported TwiFork capability: {cap.value}",
            provider_id="twifork",
            capability=cap,
        )

    async def _execute_search_users(
        self,
        client: twikit.Client,
        query: XResearchQuery,
        ctx: XExecutionContext,
        cookies: dict[str, str],
    ) -> XQueryResult:
        users: list[XUserProfile] = []
        seen_ids: set[str] = set()
        pages_read = 0
        next_cursor: str | None = query.cursor
        seen_cursors: set[str] = {query.cursor} if query.cursor else set()
        warnings: list[str] = []
        current_result: Any = None
        count = min(20, query.budget.max_posts)
        search_q = query.query or ""

        while pages_read < query.budget.max_pages and len(users) < query.budget.max_posts:
            ctx.check_run_fence()
            if ctx.is_cancelled():
                if users:
                    return XQueryResult(
                        users=tuple(users[: query.budget.max_posts]),
                        coverage=XCoverageReport(
                            complete=False,
                            partial=True,
                            returned_count=len(users[: query.budget.max_posts]),
                            pages_read=pages_read,
                            truncated_reason="cancelled",
                            next_cursor=next_cursor,
                            provider_id="twifork",
                            provider_version=self._version,
                            source_query_kind="twifork_search_users",
                        ),
                        warnings=tuple(warnings),
                    )
                raise XProviderError(
                    XErrorCode.CANCELLED,
                    "TwiFork search_users cancelled",
                    provider_id="twifork",
                    capability=query.capability,
                )

            try:
                if current_result is None:
                    page = await client.search_user(search_q, count=count, cursor=query.cursor)
                else:
                    page = await current_result.next()
            except BaseException as exc:
                mapped = classify_twifork_error(exc, capability=query.capability, cookies=cookies)
                if users:
                    partial = XQueryResult(
                        users=tuple(users[: query.budget.max_posts]),
                        coverage=XCoverageReport(
                            complete=False,
                            partial=True,
                            returned_count=len(users[: query.budget.max_posts]),
                            pages_read=pages_read,
                            truncated_reason=f"upstream_error:{mapped.code.value}",
                            next_cursor=next_cursor,
                            provider_id="twifork",
                            provider_version=self._version,
                            source_query_kind="twifork_search_users",
                        ),
                        warnings=tuple(warnings),
                    )
                    raise XProviderError(
                        mapped.code,
                        mapped.message,
                        provider_id="twifork",
                        capability=query.capability,
                        http_status=mapped.http_status,
                        rate_limit_reset=mapped.rate_limit_reset,
                        retryable=mapped.retryable,
                        partial_result=partial,
                    ) from exc
                raise mapped from exc

            pages_read += 1
            current_result = page
            items = list(page) if page is not None else []
            for raw_user in items:
                profile = _normalize_user(raw_user, provider_version=self._version)
                if profile.user_id not in seen_ids:
                    seen_ids.add(profile.user_id)
                    users.append(profile)

            raw_next = getattr(page, "next_cursor", None)
            next_cursor = str(raw_next) if raw_next else None
            if not items or next_cursor is None:
                break
            if next_cursor in seen_cursors:
                warnings.append("cursor_loop_detected")
                return XQueryResult(
                    users=tuple(users[: query.budget.max_posts]),
                    coverage=XCoverageReport(
                        complete=False,
                        partial=True,
                        returned_count=len(users[: query.budget.max_posts]),
                        pages_read=pages_read,
                        truncated_reason="cursor_loop_detected",
                        next_cursor=None,
                        provider_id="twifork",
                        provider_version=self._version,
                        source_query_kind="twifork_search_users",
                    ),
                    warnings=tuple(warnings),
                )
            seen_cursors.add(next_cursor)

        capped = tuple(users[: query.budget.max_posts])
        truncated_reason: str | None = None
        if len(users) > len(capped):
            truncated_reason = "max_posts_reached"
        elif pages_read >= query.budget.max_pages and next_cursor is not None:
            truncated_reason = "max_pages_reached"
        elif next_cursor is not None:
            truncated_reason = "more_pages_available"

        return XQueryResult(
            users=capped,
            coverage=XCoverageReport(
                complete=truncated_reason is None,
                partial=truncated_reason is not None,
                returned_count=len(capped),
                pages_read=pages_read,
                truncated_reason=truncated_reason,
                next_cursor=next_cursor,
                provider_id="twifork",
                provider_version=self._version,
                source_query_kind="twifork_search_users",
            ),
            warnings=tuple(warnings),
        )

    async def _execute_get_lists(
        self,
        client: twikit.Client,
        query: XResearchQuery,
        ctx: XExecutionContext,
        cookies: dict[str, str],
    ) -> XQueryResult:
        ctx.check_run_fence()
        if ctx.is_cancelled():
            raise XProviderError(
                XErrorCode.CANCELLED,
                "TwiFork get_lists cancelled",
                provider_id="twifork",
                capability=query.capability,
            )
        count = min(100, query.budget.max_posts)
        page = await client.get_lists(count=count, cursor=query.cursor)
        items = list(page) if page is not None else []
        raw_next = getattr(page, "next_cursor", None)
        next_cursor = str(raw_next) if raw_next else None
        list_summaries = tuple(f"list:{_safe_attr(item, 'id')}:{_safe_attr(item, 'name') or ''}" for item in items)
        return XQueryResult(
            coverage=XCoverageReport(
                complete=next_cursor is None,
                partial=next_cursor is not None,
                returned_count=len(items),
                pages_read=1,
                truncated_reason="more_pages_available" if next_cursor is not None else None,
                next_cursor=next_cursor,
                provider_id="twifork",
                provider_version=self._version,
                source_query_kind="twifork_lists",
            ),
            warnings=list_summaries,
        )

    async def _execute_get_notifications(
        self,
        client: twikit.Client,
        query: XResearchQuery,
        ctx: XExecutionContext,
        cookies: dict[str, str],
    ) -> XQueryResult:
        raw_type = (query.query or "All").strip()
        notif_type = cast(
            Literal["All", "Verified", "Mentions"],
            raw_type if raw_type in _NOTIFICATION_TYPES else "All",
        )
        source_query_kind = f"twifork_notifications_{notif_type.lower()}"
        retrieved_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        posts: list[XPostObservation] = []
        users_by_id: dict[str, XUserProfile] = {}
        notif_count = 0
        pages_read = 0
        next_cursor: str | None = query.cursor
        seen_cursors: set[str] = {query.cursor} if query.cursor else set()
        warnings: list[str] = []
        current_result: Any = None
        count = min(40, query.budget.max_posts)

        while pages_read < query.budget.max_pages and notif_count < query.budget.max_posts:
            ctx.check_run_fence()
            if ctx.is_cancelled():
                if notif_count > 0:
                    return self._finalize_post_result(
                        posts,
                        query=query,
                        pages_read=pages_read,
                        next_cursor=next_cursor,
                        source_query_kind=source_query_kind,
                        truncated_reason="cancelled",
                        warnings=warnings,
                        users=tuple(users_by_id.values()),
                        override_returned_count=notif_count,
                    )
                raise XProviderError(
                    XErrorCode.CANCELLED,
                    "TwiFork get_notifications cancelled",
                    provider_id="twifork",
                    capability=query.capability,
                )

            try:
                if current_result is None:
                    page = await client.get_notifications(notif_type, count=count, cursor=query.cursor)
                else:
                    page = await current_result.next()
            except BaseException as exc:
                mapped = classify_twifork_error(exc, capability=query.capability, cookies=cookies)
                if notif_count > 0:
                    partial = self._finalize_post_result(
                        posts,
                        query=query,
                        pages_read=pages_read,
                        next_cursor=next_cursor,
                        source_query_kind=source_query_kind,
                        truncated_reason=f"upstream_error:{mapped.code.value}",
                        warnings=warnings,
                        users=tuple(users_by_id.values()),
                        override_returned_count=notif_count,
                    )
                    raise XProviderError(
                        mapped.code,
                        mapped.message,
                        provider_id="twifork",
                        capability=query.capability,
                        http_status=mapped.http_status,
                        rate_limit_reset=mapped.rate_limit_reset,
                        retryable=mapped.retryable,
                        partial_result=partial,
                    ) from exc
                raise mapped from exc

            pages_read += 1
            current_result = page
            items = list(page) if page is not None else []
            for notif in items:
                notif_count += 1
                raw_tweet = _safe_attr(notif, "tweet")
                if raw_tweet is not None:
                    posts.append(
                        _normalize_tweet(
                            raw_tweet,
                            retrieved_at=retrieved_at,
                            provider_version=self._version,
                            source_query_kind=source_query_kind,
                        )
                    )
                raw_user = _safe_attr(notif, "from_user")
                if raw_user is not None:
                    profile = _normalize_user(raw_user, provider_version=self._version)
                    users_by_id.setdefault(profile.user_id, profile)

            raw_next = getattr(page, "next_cursor", None)
            next_cursor = str(raw_next) if raw_next else None
            if not items or next_cursor is None:
                break
            if next_cursor in seen_cursors:
                warnings.append("cursor_loop_detected")
                return self._finalize_post_result(
                    posts,
                    query=query,
                    pages_read=pages_read,
                    next_cursor=None,
                    source_query_kind=source_query_kind,
                    truncated_reason="cursor_loop_detected",
                    warnings=warnings,
                    users=tuple(users_by_id.values()),
                    override_returned_count=notif_count,
                )
            seen_cursors.add(next_cursor)

        return self._finalize_post_result(
            posts,
            query=query,
            pages_read=pages_read,
            next_cursor=next_cursor,
            source_query_kind=source_query_kind,
            warnings=warnings,
            users=tuple(users_by_id.values()),
            override_returned_count=notif_count,
        )

    async def execute_write(
        self,
        capability: XCapability,
        payload: dict[str, Any],
        ctx: XExecutionContext,
    ) -> dict[str, Any]:
        """Internal write helper for R7, strictly gated behind enable_write_capabilities and write_scope_granted."""
        if capability not in WRITE_CAPABILITIES:
            raise XProviderError(
                XErrorCode.UNSUPPORTED_CAPABILITY,
                f"Capability {capability.value} is not a write capability",
                provider_id="twifork",
                capability=capability,
            )
        if not self._enable_write_capabilities:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "TwiFork write capabilities are disabled by default",
                provider_id="twifork",
                capability=capability,
            )
        if not ctx.written_permission_attested:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "TwiFork write requires verified X written permission (fail-closed)",
                provider_id="twifork",
                capability=capability,
            )
        if not ctx.user_consent_attested:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "TwiFork write requires explicit user consent attestation (fail-closed)",
                provider_id="twifork",
                capability=capability,
            )
        ctx.check_run_fence()
        if ctx.is_cancelled():
            raise XProviderError(
                XErrorCode.CANCELLED,
                "TwiFork write cancelled",
                provider_id="twifork",
                capability=capability,
            )
        if not ctx.write_scope_granted:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Write capability {capability.value} requires write_scope_granted",
                provider_id="twifork",
                capability=capability,
            )

        if self._lease_acquirer is not None:
            async with self._lease_acquirer(ctx, "write") as active_lease:
                cookies = dict(active_lease.get_cookies())
                if not cookies.get("auth_token") or not cookies.get("ct0"):
                    raise XProviderError(
                        XErrorCode.LOGIN_REQUIRED,
                        "TwiFork write lease missing required auth_token/ct0 cookies",
                        provider_id="twifork",
                        capability=capability,
                    )
                for v in cookies.values():
                    register_secret(v)

                def _pre_send(_req: httpx.Request) -> None:
                    ctx.check_run_fence()
                    if ctx.is_cancelled():
                        raise XProviderError(
                            XErrorCode.CANCELLED,
                            "TwiFork write cancelled before outbound HTTP send",
                            provider_id="twifork",
                            capability=capability,
                        )
                    if self._lease_validator is not None:
                        self._call_lease_validator(active_lease, "write", ctx, _req)
                    elif (
                        getattr(active_lease, "is_released", False)
                        or getattr(active_lease, "is_revoked", False)
                        or getattr(active_lease, "is_expired", False)
                    ):
                        raise XProviderError(
                            XErrorCode.LOGIN_REQUIRED,
                            "Credential lease released, revoked, or expired before write HTTP send",
                            provider_id="twifork",
                            capability=capability,
                        )

                cred_ver = int(getattr(active_lease, "credential_version", 1)) if active_lease is not None else 1
                cred_ref = getattr(active_lease, "credential_ref", None) if active_lease is not None else None
                p_ctx = self._make_permit_ctx(ctx, credential_version=cred_ver, credential_ref=cred_ref, is_write=True)

                def _pre_send_write_with_fence(req: httpx.Request) -> None:
                    ctx.check_run_fence()
                    if _pre_send is not None:
                        _pre_send(req)

                client = self._build_client(
                    ctx, cookies, pre_send_validator=_pre_send_write_with_fence, permit_ctx=p_ctx
                )
                return await self._execute_write_with_client(client, capability, payload, cookies)
        cookies = await self._load_cookies(ctx, capability=capability)
        client = self._build_client(ctx, cookies)
        return await self._execute_write_with_client(client, capability, payload, cookies)

    async def _execute_write_with_client(
        self,
        client: Any,
        capability: XCapability,
        payload: dict[str, Any],
        cookies: dict[str, str],
    ) -> dict[str, Any]:
        try:
            if capability == XCapability.WRITE_CREATE_POST:
                tweet = await client.create_tweet(
                    text=str(payload.get("text", "")),
                    media_ids=payload.get("media_ids"),
                )
                return {"post_id": str(_safe_attr(tweet, "id") or ""), "capability": capability.value}

            def _req_field(*keys: str) -> str:
                for k in keys:
                    val = payload.get(k)
                    if val is not None and str(val).strip():
                        return str(val).strip()
                raise XProviderError(
                    XErrorCode.BLOCKED_POLICY,
                    f"Missing required write payload field (expected one of {', '.join(keys)})",
                    provider_id="twifork",
                    capability=capability,
                )

            if capability == XCapability.WRITE_REPLY:
                reply_to = _req_field("target_post_id", "reply_to_post_id")
                tweet = await client.create_tweet(
                    text=str(payload.get("text", "")),
                    reply_to=reply_to,
                    media_ids=payload.get("media_ids") or None,
                )
                return {"post_id": str(_safe_attr(tweet, "id") or ""), "capability": capability.value}
            if capability == XCapability.WRITE_QUOTE:
                quote_url = _req_field("attachment_url", "quote_url")
                tweet = await client.create_tweet(
                    text=str(payload.get("text", "")),
                    attachment_url=quote_url,
                    media_ids=payload.get("media_ids") or None,
                )
                return {"post_id": str(_safe_attr(tweet, "id") or ""), "capability": capability.value}
            if capability == XCapability.WRITE_LIKE:
                post_id = _req_field("target_post_id", "post_id")
                await client.favorite_tweet(post_id)
                return {"post_id": post_id, "capability": capability.value}
            if capability == XCapability.WRITE_REPOST:
                post_id = _req_field("target_post_id", "post_id")
                await client.retweet(post_id)
                return {"post_id": post_id, "capability": capability.value}
            if capability == XCapability.WRITE_BOOKMARK:
                post_id = _req_field("target_post_id", "post_id")
                await client.bookmark_tweet(post_id)
                return {"post_id": post_id, "capability": capability.value}
            if capability == XCapability.WRITE_FOLLOW:
                user_id = _req_field("target_user_id", "user_id")
                if bool(payload.get("unfollow")):
                    user = await client.unfollow_user(user_id)
                    return {
                        "user_id": str(_safe_attr(user, "id") or user_id),
                        "capability": capability.value,
                        "action": "unfollow",
                    }
                user = await client.follow_user(user_id)
                return {
                    "user_id": str(_safe_attr(user, "id") or user_id),
                    "capability": capability.value,
                    "action": "follow",
                }
            if capability == XCapability.WRITE_DELETE_POST:
                post_id = _req_field("target_post_id", "post_id")
                await client.delete_tweet(post_id)
                return {"post_id": post_id, "capability": capability.value}
            if capability == XCapability.WRITE_SEND_DM:
                user_id = _req_field("target_user_id", "user_id")
                msg = await client.send_dm(user_id, str(payload.get("text", "")))
                return {"message_id": str(_safe_attr(msg, "id") or ""), "capability": capability.value}
            raise XProviderError(
                XErrorCode.UNSUPPORTED_CAPABILITY,
                f"Unhandled write capability: {capability.value}",
                provider_id="twifork",
                capability=capability,
            )
        except XProviderError:
            raise
        except BaseException as exc:
            raise classify_twifork_error(exc, capability=capability, cookies=cookies) from exc
        finally:
            await client.http.aclose()
