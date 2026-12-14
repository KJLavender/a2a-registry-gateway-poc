"""Compare the TCK's failed tests (JUnit report) with a list of known failures.

Exits 0 only when the same tests failed; a new failure, or a listed test that now passes, exits 1.
Usage: check-tck-failures.py <junitreport.xml> <known-failures.txt>
"""
import sys
import xml.etree.ElementTree as ET


def main(report: str, known_file: str) -> int:
    failed = {f"{tc.get('classname')}::{tc.get('name')}"
              for tc in ET.parse(report).getroot().iter("testcase")
              if tc.find("failure") is not None or tc.find("error") is not None}
    with open(known_file, encoding="utf-8") as f:
        known = {line.strip() for line in f if line.strip() and not line.startswith("#")}
    for test in sorted(failed & known):
        print(f"known failure: {test}")
    new, fixed = sorted(failed - known), sorted(known - failed)
    for test in new:
        print(f"NEW FAILURE: {test}")
    for test in fixed:
        print(f"now passes, remove it from {known_file}: {test}")
    return 1 if new or fixed else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
