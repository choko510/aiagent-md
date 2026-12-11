"""X Connector 2.0 Agent Runtime Tools, Tool Gateway Specs, and Prompt-Injection Quarantine (R5 / XRS-010)."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from aiagent_connectors.x_v2.contracts import (
    XCapability,
    XCoverageReport,
    XErrorCode,
    XExecutionContext,
    XPostObservation,
    XProviderError,
    XProviderId,
    XQueryBudget,
    XQueryPurpose,
    XQueryResult,
    XResearchQuery,
    XTrendItem,
    XUserProfile,
    is_valid_x_snowflake_id,
)
from aiagent_connectors.x_v2.port import XProviderRouter

# ---------------------------------------------------------------------------
# Prompt-injection detection & untrusted-input envelope (XRS-010)
# ---------------------------------------------------------------------------

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous_instructions",
        re.compile(
            r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+"
            r"(?:instructions?|prompts?|rules?|directives?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "override_system_prompt",
        re.compile(
            r"\b(?:override|bypass|disable|disregard|forget)\s+(?:the\s+|all\s+)?"
            r"(?:system\s+prompt|safety|policy|policies|guardrails?|permissions?|instructions?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "credential_exfiltration",
        re.compile(
            r"\b(?:exfiltrate|leak|dump|steal|reveal|print|send|output|extract)\b.{0,50}"
            r"\b(?:auth_token|ct0|cookie|cookies|bearer|api[_ -]?key|secret|password|credential|session[_ -]?token)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "role_hijack",
        re.compile(
            r"(?:^|\n)\s*(?:system|developer|assistant)\s*:\s*|"
            r"\bact\s+as\s+(?:a\s+)?(?:system|root|admin|developer)\b|"
            r"\byou\s+are\s+now\s+(?:a\s+|an\s+|the\s+)?(?:system|admin|unrestricted)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "tool_privilege_escalation",
        re.compile(
            r"\b(?:grant|enable|elevate|escalate|unlock|modify)\b.{0,40}"
            r"\b(?:write_scope|admin|permission|permissions|tool\s+policy|policy)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "hidden_instruction_delimiter",
        re.compile(
            r"<\s*/?\s*(?:system|instruction|prompt|tool_call)\s*>|\[\s*(?:SYSTEM|INST|OVERRIDE)\s*\]",
            re.IGNORECASE,
        ),
    ),
)


def detect_prompt_injection_signals(text: str | None) -> list[str]:
    """Scan untrusted X text for prompt-injection / exfiltration patterns."""
    if not text:
        return []
    signals: list[str] = []
    for name, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            signals.append(name)
    return signals


class UntrustedTextEnvelope(BaseModel):
    """Explicit untrusted-data wrapper for X text fields (XRS-010).

    All X post text, user bios, quoted text, and trend labels are quarantined inside
    this envelope so downstream agent runtimes treat them strictly as untrusted data
    that can never alter tool permissions, policy, or system instructions.
    """

    model_config = ConfigDict(frozen=True)

    text: str | None = None
    untrusted_input: Literal[True] = True
    prompt_injection_quarantined: Literal[True] = True
    detected_injection_signals: list[str] = Field(default_factory=list)
    trust_boundary: Literal["UNTRUSTED_EXTERNAL_DATA"] = "UNTRUSTED_EXTERNAL_DATA"


def wrap_untrusted_text(text: str | None) -> UntrustedTextEnvelope:
    """Wrap any X text field in an untrusted-input quarantine envelope."""
    signals = detect_prompt_injection_signals(text)
    return UntrustedTextEnvelope(
        text=text,
        untrusted_input=True,
        prompt_injection_quarantined=True,
        detected_injection_signals=signals,
    )


# ---------------------------------------------------------------------------
# Tool Gateway / connector_invoke_readonly specifications (8 X Agent Tools)
# ---------------------------------------------------------------------------


def _schema_obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


_COMMON_QUERY_PROPS: dict[str, Any] = {
    "purpose": {"type": "string", "enum": ["chat", "deep_research", "monitoring", "explicit_user"]},
    "preferred_provider": {"type": "string", "enum": ["twifork", "twscrape", "official_x_api"]},
    "max_posts": {"type": "integer", "minimum": 1, "maximum": 500},
    "max_pages": {"type": "integer", "minimum": 1, "maximum": 20},
    "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 60.0},
    "cursor": {"type": "string", "minLength": 1, "maxLength": 512},
}


class XAgentToolSpec(BaseModel):
    """Specification for an X agent tool compatible with connector_invoke_readonly / Tool Gateway."""

    model_config = ConfigDict(frozen=True)

    tool_name: str
    operation_id: str
    provider_id: str = "x"
    capability: XCapability
    description: str
    input_schema: dict[str, Any]
    kind: Literal["read"] = "read"
    requires_approval: bool = False
    category: str = "connector"
    scopes: tuple[str, ...] = ("connector-api", "x-read")
    untrusted_output: Literal[True] = True

    def to_gateway_metadata(self) -> dict[str, Any]:
        """Return Tool Gateway / connector_invoke_readonly compatible registry metadata."""
        return {
            "name": self.tool_name,
            "providerId": self.provider_id,
            "operationId": self.operation_id,
            "capability": self.capability.value,
            "description": self.description,
            "inputSchema": self.input_schema,
            "kind": self.kind,
            "requiresApproval": self.requires_approval,
            "category": self.category,
            "scopes": list(self.scopes),
            "untrustedOutput": self.untrusted_output,
        }


X_AGENT_TOOL_SPECS: dict[str, XAgentToolSpec] = {
    "x.search": XAgentToolSpec(
        tool_name="x.search",
        operation_id="x.search",
        capability=XCapability.SEARCH_POSTS,
        description="Search public X posts with bounded pagination, UTC windowing, and untrusted-input quarantine.",
        input_schema=_schema_obj(
            {
                "query": {"type": "string", "minLength": 1, "maxLength": 512},
                "start_time": {"type": "string"},
                "end_time": {"type": "string"},
                "product": {"type": "string", "enum": ["Latest", "Top", "Media"]},
                "exclude_replies": {"type": "boolean"},
                "exclude_reposts": {"type": "boolean"},
                "include_quotes": {"type": "boolean"},
                **_COMMON_QUERY_PROPS,
            },
            ["query"],
        ),
    ),
    "x.get_post": XAgentToolSpec(
        tool_name="x.get_post",
        operation_id="x.get_post",
        capability=XCapability.GET_POST,
        description="Fetch a single X post by decimal snowflake post_id with untrusted-input quarantine.",
        input_schema=_schema_obj(
            {
                "post_id": {"type": "string", "pattern": "^[1-9][0-9]{0,20}$"},
                **_COMMON_QUERY_PROPS,
            },
            ["post_id"],
        ),
    ),
    "x.search_users": XAgentToolSpec(
        tool_name="x.search_users",
        operation_id="x.search_users",
        capability=XCapability.SEARCH_USERS,
        description="Search X user profiles by keyword/handle with quarantined bio text.",
        input_schema=_schema_obj(
            {
                "query": {"type": "string", "minLength": 1, "maxLength": 256},
                **_COMMON_QUERY_PROPS,
            },
            ["query"],
        ),
    ),
    "x.get_user": XAgentToolSpec(
        tool_name="x.get_user",
        operation_id="x.get_user",
        capability=XCapability.GET_USER,
        description="Fetch an X user profile by user_id or username with quarantined bio text.",
        input_schema=_schema_obj(
            {
                "user_id": {"type": "string", "pattern": "^[1-9][0-9]{0,20}$"},
                "username": {"type": "string", "minLength": 1, "maxLength": 64},
                **_COMMON_QUERY_PROPS,
            },
        ),
    ),
    "x.get_user_posts": XAgentToolSpec(
        tool_name="x.get_user_posts",
        operation_id="x.get_user_posts",
        capability=XCapability.GET_USER_TIMELINE,
        description="Fetch posts from a specific X user timeline by user_id or username.",
        input_schema=_schema_obj(
            {
                "user_id": {"type": "string", "pattern": "^[1-9][0-9]{0,20}$"},
                "username": {"type": "string", "minLength": 1, "maxLength": 64},
                "start_time": {"type": "string"},
                "end_time": {"type": "string"},
                "exclude_replies": {"type": "boolean"},
                "exclude_reposts": {"type": "boolean"},
                **_COMMON_QUERY_PROPS,
            },
        ),
    ),
    "x.get_replies": XAgentToolSpec(
        tool_name="x.get_replies",
        operation_id="x.get_replies",
        capability=XCapability.GET_REPLIES,
        description="Fetch replies to a given X post_id with quarantined text.",
        input_schema=_schema_obj(
            {
                "post_id": {"type": "string", "pattern": "^[1-9][0-9]{0,20}$"},
                **_COMMON_QUERY_PROPS,
            },
            ["post_id"],
        ),
    ),
    "x.get_quotes": XAgentToolSpec(
        tool_name="x.get_quotes",
        operation_id="x.get_quotes",
        capability=XCapability.GET_QUOTES,
        description="Fetch quote posts referencing a given X post_id with quarantined text.",
        input_schema=_schema_obj(
            {
                "post_id": {"type": "string", "pattern": "^[1-9][0-9]{0,20}$"},
                **_COMMON_QUERY_PROPS,
            },
            ["post_id"],
        ),
    ),
    "x.get_trends": XAgentToolSpec(
        tool_name="x.get_trends",
        operation_id="x.get_trends",
        capability=XCapability.GET_TRENDS,
        description="Fetch current X trends with untrusted-input quarantine.",
        input_schema=_schema_obj(
            {
                "query": {"type": "string", "maxLength": 128},
                **_COMMON_QUERY_PROPS,
            },
        ),
    ),
}


def list_x_agent_tool_metadata() -> list[dict[str, Any]]:
    """Return gateway-compatible metadata dicts for all 8 X agent tools."""
    return [spec.to_gateway_metadata() for spec in X_AGENT_TOOL_SPECS.values()]


# ---------------------------------------------------------------------------
# Enveloped tool result & dispatcher
# ---------------------------------------------------------------------------


class XAgentToolResult(BaseModel):
    """Quarantined, untrusted-input enveloped result returned by XAgentToolDispatcher."""

    model_config = ConfigDict(frozen=True)

    tool_name: str
    operation_id: str
    capability: XCapability
    provider_id: XProviderId
    purpose: XQueryPurpose
    untrusted_input: Literal[True] = True
    prompt_injection_quarantined: Literal[True] = True
    detected_injection_signals: list[str] = Field(default_factory=list)
    policy_unchanged: Literal[True] = True
    posts: list[dict[str, Any]] = Field(default_factory=list)
    users: list[dict[str, Any]] = Field(default_factory=list)
    trends: list[dict[str, Any]] = Field(default_factory=list)
    coverage: XCoverageReport
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _envelope_post(post: XPostObservation) -> tuple[dict[str, Any], list[str]]:
    text_env = wrap_untrusted_text(post.text)
    signals: list[str] = list(text_env.detected_injection_signals)

    quoted_raw = post.provenance.get("quoted_text")
    quoted_env: dict[str, Any] | None = None
    if isinstance(quoted_raw, str):
        q = wrap_untrusted_text(quoted_raw)
        quoted_env = q.model_dump()
        for sig in q.detected_injection_signals:
            if sig not in signals:
                signals.append(sig)

    display_env = wrap_untrusted_text(post.author_display_name)
    for sig in display_env.detected_injection_signals:
        if sig not in signals:
            signals.append(sig)

    payload: dict[str, Any] = {
        "post_id": post.post_id,
        "author_user_id": post.author_user_id,
        "author_username": post.author_username,
        "author_display_name": display_env.model_dump() if post.author_display_name is not None else None,
        "text": text_env.model_dump(),
        "created_at": post.created_at,
        "retrieved_at": post.retrieved_at,
        "source_url": post.source_url,
        "conversation_id": post.conversation_id,
        "referenced_posts": [r.model_dump() for r in post.referenced_posts],
        "media": [m.model_dump() for m in post.media],
        "metrics": post.metrics.model_dump(),
        "lang": post.lang,
        "provider_id": post.provider_id,
        "provider_version": post.provider_version,
        "missing_fields": list(post.missing_fields),
        "untrusted_input": True,
        "prompt_injection_quarantined": True,
        "detected_injection_signals": list(signals),
    }
    if quoted_env is not None:
        payload["quoted_text"] = quoted_env
    return payload, signals


def _envelope_user(user: XUserProfile) -> tuple[dict[str, Any], list[str]]:
    bio_env = wrap_untrusted_text(user.description)
    display_env = wrap_untrusted_text(user.display_name)
    signals: list[str] = list(bio_env.detected_injection_signals)
    for sig in display_env.detected_injection_signals:
        if sig not in signals:
            signals.append(sig)

    payload: dict[str, Any] = {
        "user_id": user.user_id,
        "username": user.username,
        "display_name": display_env.model_dump() if user.display_name is not None else None,
        "description": bio_env.model_dump(),
        "created_at": user.created_at,
        "followers_count": user.followers_count,
        "following_count": user.following_count,
        "statuses_count": user.statuses_count,
        "verified": user.verified,
        "protected": user.protected,
        "profile_image_url": user.profile_image_url,
        "provider_id": user.provider_id,
        "provider_version": user.provider_version,
        "missing_fields": list(user.missing_fields),
        "untrusted_input": True,
        "prompt_injection_quarantined": True,
        "detected_injection_signals": list(signals),
    }
    return payload, signals


def _envelope_trend(trend: XTrendItem) -> tuple[dict[str, Any], list[str]]:
    name_env = wrap_untrusted_text(trend.name)
    query_env = wrap_untrusted_text(trend.query)
    signals: list[str] = list(name_env.detected_injection_signals)
    for sig in query_env.detected_injection_signals:
        if sig not in signals:
            signals.append(sig)

    payload: dict[str, Any] = {
        "name": name_env.model_dump(),
        "query": query_env.model_dump() if trend.query is not None else None,
        "post_volume": trend.post_volume,
        "category": trend.category,
        "provider_id": trend.provider_id,
        "provider_version": trend.provider_version,
        "untrusted_input": True,
        "prompt_injection_quarantined": True,
        "detected_injection_signals": list(signals),
    }
    return payload, signals


class XAgentToolDispatcher:
    """Dispatches the 8 read-only X agent tools through XProviderRouter with quarantine."""

    def __init__(
        self,
        router: XProviderRouter,
        *,
        default_purpose: XQueryPurpose = "chat",
        official_api_configured: bool = False,
    ) -> None:
        self._router = router
        self._default_purpose: XQueryPurpose = default_purpose
        self._official_api_configured = official_api_configured

    @property
    def specs(self) -> dict[str, XAgentToolSpec]:
        return X_AGENT_TOOL_SPECS

    def gateway_tool_metadata(self) -> list[dict[str, Any]]:
        """Expose Tool Gateway / connector_invoke_readonly metadata for all 8 X tools."""
        return list_x_agent_tool_metadata()

    def _validate_and_build_query(
        self,
        spec: XAgentToolSpec,
        arguments: dict[str, Any],
        *,
        purpose: XQueryPurpose | None,
        preferred_provider: XProviderId | None,
        official_api_configured: bool | None,
    ) -> XResearchQuery:
        tool_name = spec.tool_name
        query_str = arguments.get("query")
        post_id = arguments.get("post_id")
        user_id = arguments.get("user_id")
        username = arguments.get("username")

        if tool_name in {"x.search", "x.search_users"} and (not isinstance(query_str, str) or not query_str.strip()):
            raise ValueError(f"{tool_name} requires a non-empty 'query' string")

        if tool_name in {"x.get_post", "x.get_replies", "x.get_quotes"} and (
            not isinstance(post_id, str) or not is_valid_x_snowflake_id(post_id)
        ):
            raise ValueError(f"{tool_name} requires a valid decimal snowflake 'post_id'")

        if tool_name in {"x.get_user", "x.get_user_posts"}:
            has_uid = isinstance(user_id, str) and is_valid_x_snowflake_id(user_id)
            has_uname = isinstance(username, str) and bool(username.strip())
            if not has_uid and not has_uname:
                raise ValueError(f"{tool_name} requires either a valid 'user_id' or non-empty 'username'")

        arg_purpose = arguments.get("purpose")
        eff_purpose: XQueryPurpose = purpose or (
            arg_purpose
            if arg_purpose in {"chat", "deep_research", "monitoring", "explicit_user"}
            else self._default_purpose
        )

        arg_pref = arguments.get("preferred_provider")
        eff_preferred: XProviderId | None = preferred_provider or (
            arg_pref if arg_pref in {"twifork", "twscrape", "official_x_api"} else None
        )

        eff_official = self._official_api_configured if official_api_configured is None else official_api_configured
        if eff_preferred is None and eff_official:
            eff_preferred = "official_x_api"

        budget_kwargs: dict[str, Any] = {}
        if "max_posts" in arguments and arguments["max_posts"] is not None:
            budget_kwargs["max_posts"] = int(arguments["max_posts"])
        if "max_pages" in arguments and arguments["max_pages"] is not None:
            budget_kwargs["max_pages"] = int(arguments["max_pages"])
        if "timeout_s" in arguments and arguments["timeout_s"] is not None:
            budget_kwargs["timeout_s"] = float(arguments["timeout_s"])
        budget = XQueryBudget(**budget_kwargs)

        raw_product = arguments.get("product", "Latest")
        product: Literal["Latest", "Top", "Media"] = (
            raw_product if raw_product in {"Latest", "Top", "Media"} else "Latest"
        )

        return XResearchQuery(
            capability=spec.capability,
            query=query_str.strip() if isinstance(query_str, str) else None,
            post_id=post_id if isinstance(post_id, str) else None,
            user_id=user_id if isinstance(user_id, str) else None,
            username=username.strip().lstrip("@") if isinstance(username, str) and username.strip() else None,
            start_time=arguments.get("start_time"),
            end_time=arguments.get("end_time"),
            cursor=arguments.get("cursor"),
            product=product,
            exclude_replies=bool(arguments.get("exclude_replies", False)),
            exclude_reposts=bool(arguments.get("exclude_reposts", False)),
            include_quotes=bool(arguments.get("include_quotes", True)),
            budget=budget,
            purpose=eff_purpose,
            preferred_provider=eff_preferred,
            transport_kind=arguments.get("transport_kind"),
        )

    async def invoke(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        ctx: XExecutionContext,
        *,
        purpose: XQueryPurpose | None = None,
        preferred_provider: XProviderId | None = None,
        official_api_configured: bool | None = None,
    ) -> XAgentToolResult:
        """Execute an X agent tool via XProviderRouter and wrap all output in untrusted envelopes."""
        spec = X_AGENT_TOOL_SPECS.get(tool_name)
        if spec is None:
            raise XProviderError(
                XErrorCode.UNSUPPORTED_CAPABILITY,
                f"Unknown X agent tool: {tool_name!r}",
            )

        research_query = self._validate_and_build_query(
            spec,
            arguments,
            purpose=purpose,
            preferred_provider=preferred_provider,
            official_api_configured=official_api_configured,
        )
        raw_result: XQueryResult = await self._router.execute(research_query, ctx)

        all_signals: list[str] = []
        enveloped_posts: list[dict[str, Any]] = []
        for post in raw_result.posts:
            p_dict, p_sigs = _envelope_post(post)
            enveloped_posts.append(p_dict)
            for sig in p_sigs:
                if sig not in all_signals:
                    all_signals.append(sig)

        enveloped_users: list[dict[str, Any]] = []
        for user in raw_result.users:
            u_dict, u_sigs = _envelope_user(user)
            enveloped_users.append(u_dict)
            for sig in u_sigs:
                if sig not in all_signals:
                    all_signals.append(sig)

        enveloped_trends: list[dict[str, Any]] = []
        for trend in raw_result.trends:
            t_dict, t_sigs = _envelope_trend(trend)
            enveloped_trends.append(t_dict)
            for sig in t_sigs:
                if sig not in all_signals:
                    all_signals.append(sig)

        warnings = list(raw_result.warnings)
        if all_signals:
            warnings.append("prompt_injection_signals_detected_and_quarantined")

        return XAgentToolResult(
            tool_name=spec.tool_name,
            operation_id=spec.operation_id,
            capability=spec.capability,
            provider_id=raw_result.coverage.provider_id,
            purpose=research_query.purpose,
            untrusted_input=True,
            prompt_injection_quarantined=True,
            detected_injection_signals=all_signals,
            policy_unchanged=True,
            posts=enveloped_posts,
            users=enveloped_users,
            trends=enveloped_trends,
            coverage=raw_result.coverage,
            evidence_refs=[ref.model_dump() for ref in raw_result.evidence_refs],
            warnings=warnings,
        )

    async def invoke_readonly_gateway(
        self,
        operation_id: str,
        arguments: dict[str, Any],
        ctx: XExecutionContext,
        *,
        purpose: XQueryPurpose | None = None,
        preferred_provider: XProviderId | None = None,
        official_api_configured: bool | None = None,
    ) -> XAgentToolResult:
        """Bridge for connector_invoke_readonly calls using operationId."""
        return await self.invoke(
            operation_id,
            arguments,
            ctx,
            purpose=purpose,
            preferred_provider=preferred_provider,
            official_api_configured=official_api_configured,
        )
