"""A successful host suite must execute at least one test, without skips."""

import sys
import xml.etree.ElementTree as ET

cases = ET.parse(sys.argv[1]).findall(".//testcase")
if not cases:
    raise SystemExit("Host verification collected no test cases")
bad = [case.get("name", "?") for case in cases
       if any(case.find(tag) is not None for tag in ("skipped", "failure", "error"))]
if bad:
    raise SystemExit(f"Host verification did not pass every case: {bad}")
print(f"Host verification: {len(cases)} executed without skips")
