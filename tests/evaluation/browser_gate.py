"""Require successful browser comparisons in the pytest report from make check-evals."""

import sys
from pathlib import Path
from xml.etree import ElementTree

BATCH_CASES = ("F01", "A03", "D01", "H02", "B01")
REQUIRED = {
    "test_revised_f01_ui_and_batch",
    *(f"test_ui_and_batch[{cid}]" for cid in BATCH_CASES),
}


def missing_cases(report: Path) -> list[str]:
    passed, unsuccessful = set(), set()
    for case in ElementTree.parse(report).iter("testcase"):
        if case.get("classname") != "tests.evaluation.test_parity":
            continue
        name = case.get("name")
        if any(child.tag in {"skipped", "failure", "error"} for child in case):
            unsuccessful.add(name)
        else:
            passed.add(name)
    return sorted(REQUIRED - (passed - unsuccessful))


if __name__ == "__main__":
    if missing := missing_cases(Path(sys.argv[1])):
        sys.exit("Missing or unsuccessful Chromium parity: " + ", ".join(missing))
    print("Chromium parity passed:", sorted(REQUIRED))
