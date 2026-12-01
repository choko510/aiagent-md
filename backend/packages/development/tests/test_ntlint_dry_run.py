"""The upstream estimate is advisory and cannot replace a scan or gate."""

from __future__ import annotations

import pytest

from aiagent_development.contracts import InvalidEvidence
from aiagent_development.ntlint_dry_run import parse_ntlint_dry_run

OUTPUT = (
    "1 test(s) in 1 file(s); 5 question(s)\n"
    "about 3,773 input tokens, $0.0002 at $0.042/Mtok\n"
    "no request was made (--dry-run)\n"
)


def parse(output: str = OUTPUT, **changes: object):
    args: dict[str, object] = {"exit_code": 0, "timed_out": False, "truncated": False, "expected_files": 1}
    args.update(changes)
    return parse_ntlint_dry_run(output, **args)  # type: ignore[arg-type]


def test_estimate_is_parsed_without_promoting_to_scan_result() -> None:
    result = parse()
    assert (result.status, result.tests, result.files, result.questions, result.estimated_input_tokens) == (
        "ESTIMATED",
        1,
        1,
        5,
        3773,
    )
    assert result.displayed_usd == "0.0002"


def test_no_tests_is_explicit() -> None:
    result = parse(
        "0 test(s) in 1 file(s); 0 question(s)\nabout 0 input tokens, $0.0000 at $0.042/Mtok\nno request was made (--dry-run)\n"
    )
    assert result.status == "NO_TESTS"


@pytest.mark.parametrize("changes", [{"exit_code": 1}, {"timed_out": True}, {"truncated": True}, {"expected_files": 2}])
def test_incomplete_execution_or_scope_is_rejected(changes: dict[str, object]) -> None:
    with pytest.raises(InvalidEvidence):
        parse(**changes)


@pytest.mark.parametrize(
    "output",
    [
        OUTPUT + "extra\n",
        OUTPUT.replace("3,773", "3,77"),
        OUTPUT.replace("no request", "request"),
        OUTPUT.replace("1 file(s)", "0 file(s)"),
    ],
)
def test_malformed_and_missing_input_are_rejected(output: str) -> None:
    with pytest.raises(InvalidEvidence):
        parse(output)
