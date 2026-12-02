"""AI-06: Isolated offline deterministic Web Extraction Engine.

Parser stack decision (2026-11):
- Uses `lxml` (BSD-3-Clause) + `beautifulsoup4` (MIT) + `cssselect` (BSD-3-Clause) directly.
- Evaluated `scrapling` 0.5.2 on PyPI (BSD-3-Clause; base deps: lxml, cssselect, orjson, tld, w3lib,
  typing_extensions; browser/stealth deps like curl_cffi/patchright/playwright are optional under
  `[fetchers]`). Chose `lxml` + `beautifulsoup4` + `cssselect` directly so the runtime/worker carries
  zero `StealthyFetcher`/`Fetcher` code surface and retains direct control over
  `lxml.html.HTMLParser(resolve_entities=False, no_network=True)`.
"""

from __future__ import annotations

PARSER_NAME = "aiagent-web-extraction"
PARSER_VERSION = "1.0.0"

from .adapters import (  # noqa: E402
    CanonicalObservationPort,
    resolve_locator_against_bytes,
    resolve_locator_node_against_bytes,
    to_canonical_observation_snapshot,
    verify_locator_against_bytes,
)

__all__ = [
    "PARSER_NAME",
    "PARSER_VERSION",
    "CanonicalObservationPort",
    "resolve_locator_against_bytes",
    "resolve_locator_node_against_bytes",
    "to_canonical_observation_snapshot",
    "verify_locator_against_bytes",
]
