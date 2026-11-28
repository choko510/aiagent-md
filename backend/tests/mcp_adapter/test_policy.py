from __future__ import annotations

from dataclasses import replace

import pytest
from aiagent_mcp_adapter.policy import PolicySet

from .helpers import descriptor


def test_policy_record_is_scoped_to_its_provider() -> None:
    desc = descriptor()
    approved = PolicySet(provider_id="provider-a", revision=1, allowlist=frozenset({"echo"})).approve(
        desc, risk_class="read", approval_required=False, actor="admin"
    )
    transplanted = PolicySet(
        provider_id="provider-b",
        revision=approved.revision,
        allowlist=approved.allowlist,
        policies=approved._policies,
    )
    decision = transplanted.decide(desc)
    assert decision.policy is None
    assert decision.reason == "provider_mismatch"


def test_policy_record_is_scoped_to_tenant_and_owner() -> None:
    desc = descriptor()
    approved = PolicySet(
        provider_id="provider-a",
        tenant_id="tenant-a",
        owner_user_id="owner-a",
        revision=1,
        allowlist=frozenset({"echo"}),
    ).approve(desc, risk_class="read", approval_required=False, actor="admin")
    transplanted = PolicySet(
        provider_id="provider-a",
        tenant_id="tenant-b",
        owner_user_id="owner-a",
        revision=approved.revision,
        allowlist=approved.allowlist,
        policies=approved._policies,
    )
    decision = transplanted.decide(desc)
    assert decision.policy is None
    assert decision.reason == "scope_mismatch"


def test_policy_requires_a_named_approver() -> None:
    desc = descriptor()
    approved = PolicySet(provider_id="provider-a", revision=1, allowlist=frozenset({"echo"})).approve(
        desc, risk_class="read", approval_required=False, actor="admin"
    )
    record = approved._policies["echo"]
    no_actor = PolicySet(
        provider_id="provider-a",
        revision=approved.revision,
        allowlist=approved.allowlist,
        policies={"echo": type(record)(**{**record.__dict__, "approved_by": " "})},
    )
    assert no_actor.decide(desc).reason == "unclassified"


def test_policy_record_identity_and_integrity_are_bound() -> None:
    desc = descriptor()
    approved = PolicySet(provider_id="provider-a", revision=1, allowlist=frozenset({"echo"})).approve(
        desc, risk_class="read", approval_required=False, actor="admin"
    )
    record = approved._policies["echo"]

    renamed = PolicySet(
        provider_id="provider-a",
        revision=approved.revision,
        allowlist=approved.allowlist,
        policies={"echo": replace(record, tool_name="other")},
    )
    assert renamed.decide(desc).reason == "record_identity_mismatch"

    tampered = PolicySet(
        provider_id="provider-a",
        revision=approved.revision,
        allowlist=approved.allowlist,
        policies={"echo": replace(record, enabled=False)},
    )
    assert tampered.decide(desc).reason == "record_integrity_failed"

    future = PolicySet(
        provider_id="provider-a",
        revision=approved.revision,
        allowlist=approved.allowlist,
        policies={"echo": replace(record, policy_revision=approved.revision + 1)},
    )
    assert future.decide(desc).reason == "policy_revision_mismatch"


def test_policy_set_is_immutable_and_has_a_stable_set_digest() -> None:
    desc = descriptor()
    approved = PolicySet(provider_id="provider-a", revision=1, allowlist=frozenset({"echo"})).approve(
        desc, risk_class="read", approval_required=False, actor="admin"
    )
    with pytest.raises(AttributeError):
        approved.revision = 2  # type: ignore[misc]
    with pytest.raises(TypeError):
        approved._policies["echo"] = approved._policies["echo"]  # type: ignore[index]
    assert approved.set_digest() == approved.set_digest()
    assert approved.set_digest() != approved.with_allowlist(("other",)).set_digest()


def test_allowlist_and_policy_must_both_match() -> None:
    desc = descriptor()
    approved = PolicySet(provider_id="provider-a", revision=1, allowlist=frozenset({"echo"})).approve(
        desc, risk_class="read", approval_required=False, actor="admin"
    )
    narrowed = approved.with_allowlist(("other",))
    decision = narrowed.decide(desc)
    assert decision.policy is None
    assert decision.reason == "not_allowlisted"
