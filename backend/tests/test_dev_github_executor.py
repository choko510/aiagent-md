"""Offline unit tests for canonical GitHub PR receipt verification (DEV-J02)."""

from __future__ import annotations

from aiagent_gateways.dev_github_executor import validate_pr_receipt


def test_validate_pr_receipt_enforces_semantic_equality_and_origin() -> None:
    good_item = {
        "number": 55,
        "html_url": "https://github.test/org/demo/pull/55",
        "title": "Demo PR",
        "body": "hello\n\n<!-- aiagent-pr-intent:int1:abcd -->",
        "draft": True,
        "head": {"sha": "a" * 40, "ref": "feat/x", "repo": {"full_name": "org/demo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/demo"}},
    }
    assert validate_pr_receipt(
        good_item,
        expected_repo="org/demo",
        expected_branch="feat/x",
        expected_sha="a" * 40,
        expected_base="main",
        expected_draft=True,
        expected_title="Demo PR",
        expected_body="hello\n\n<!-- aiagent-pr-intent:int1:abcd -->",
        api_host="api.github.test",
    ) == (55, "https://github.test/org/demo/pull/55")

    for bad_patch in (
        {"base": {"ref": "wrong", "repo": {"full_name": "org/demo"}}},
        {"draft": False},
        {"title": "Other"},
        {"body": "tampered"},
        {"html_url": "https://evil.example/org/demo/pull/55"},
        {"html_url": "https://github.test/other/demo/pull/55"},
        {"head": {"sha": "a" * 40, "ref": "feat/x", "repo": {"full_name": "fork/demo"}}},
        {"base": {"ref": "main", "repo": {"full_name": "fork/demo"}}},
    ):
        assert (
            validate_pr_receipt(
                {**good_item, **bad_patch},
                expected_repo="org/demo",
                expected_branch="feat/x",
                expected_sha="a" * 40,
                expected_base="main",
                expected_draft=True,
                expected_title="Demo PR",
                expected_body="hello\n\n<!-- aiagent-pr-intent:int1:abcd -->",
                api_host="api.github.test",
            )
            is None
        )
