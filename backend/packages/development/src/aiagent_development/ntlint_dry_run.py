"""Parse ntlint 0.1.1 dry-run estimates without treating them as scan results."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .contracts import InvalidEvidence
from .ntlint_limits import MAX_NTLINT_FILES

_COUNTS = re.compile(r"([0-9]{1,8}) test\(s\) in ([0-9]{1,8}) file\(s\); ([0-9]{1,8}) question\(s\)")
_ESTIMATE = re.compile(
    r"about (0|[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*) input tokens, \$(\d{1,8}\.\d{4}) at \$(\d{1,8}\.\d+)/Mtok"
)


@dataclass(frozen=True, slots=True)
class NtlintDryRunEstimate:
    status: Literal["ESTIMATED", "NO_TESTS"]
    tests: int
    files: int
    questions: int
    estimated_input_tokens: int
    displayed_usd: str
    displayed_usd_per_million: str


def parse_ntlint_dry_run(
    output: str, *, exit_code: int, timed_out: bool, truncated: bool, expected_files: int
) -> NtlintDryRunEstimate:
    """Return an advisory estimate; it is neither authenticated nor a cost limit.

    A trusted caller must bind the bytes and execution result to the approved
    recipe, current source and live authority before displaying this value.
    The CLI rounds USD to four decimals and its token count is only an estimate.
    """
    if (
        type(exit_code) is not int
        or exit_code != 0
        or timed_out is not False
        or truncated is not False
        or type(expected_files) is not int
        or not 1 <= expected_files <= MAX_NTLINT_FILES
        or not isinstance(output, str)
        or len(output) > 1024
    ):
        raise InvalidEvidence("ntlint dry-run incomplete")
    lines = output.splitlines()
    if len(lines) != 3 or lines[2] != "no request was made (--dry-run)":
        raise InvalidEvidence("invalid ntlint dry-run output")
    counts = _COUNTS.fullmatch(lines[0])
    estimate = _ESTIMATE.fullmatch(lines[1])
    if counts is None or estimate is None:
        raise InvalidEvidence("invalid ntlint dry-run output")
    tests, files, questions = (int(value) for value in counts.groups())
    tokens = int(estimate.group(1).replace(",", ""))
    if (
        files != expected_files
        or max(tests, questions, tokens) > 10_000_000
        or (tests == 0 and (questions != 0 or tokens != 0))
    ):
        raise InvalidEvidence("inconsistent ntlint dry-run output")
    return NtlintDryRunEstimate(
        "NO_TESTS" if tests == 0 else "ESTIMATED", tests, files, questions, tokens, estimate.group(2), estimate.group(3)
    )
