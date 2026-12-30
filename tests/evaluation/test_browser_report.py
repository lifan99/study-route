"""A filtered or skipped browser comparison must not pass the release check."""

from xml.etree import ElementTree as ET

import pytest
from evaluation.browser_gate import missing_cases

BROWSER = "tests.evaluation.test_parity"
CASES = (
    "test_ui_and_batch[A03]",
    "test_ui_and_batch[B01]",
    "test_ui_and_batch[D01]",
    "test_ui_and_batch[F01]",
    "test_ui_and_batch[H02]",
    "test_revised_f01_ui_and_batch",
)


def report(tmp_path, *, omit=None, status=None, module=BROWSER):
    suite = ET.Element("testsuite")
    for name in CASES:
        if name != omit:
            ET.SubElement(suite, "testcase", name=name, classname=BROWSER)
    if omit and status:
        case = ET.SubElement(suite, "testcase", name=omit, classname=module)
        ET.SubElement(case, status).text = "diagnostic"
    elif omit and module != BROWSER:
        ET.SubElement(suite, "testcase", name=omit, classname=module)
    path = tmp_path / "report.xml"
    ET.ElementTree(suite).write(path)
    return path


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("status", [None, "skipped", "error", "failure"])
def test_requires_each_browser_result(tmp_path, name, status):
    assert missing_cases(report(tmp_path, omit=name, status=status)) == [name]


def test_unrelated_module_cannot_supply_the_missing_result(tmp_path):
    name = "test_ui_and_batch[F01]"
    assert missing_cases(report(tmp_path, omit=name, module="tests.other")) == [name]


def test_captured_output_does_not_invalidate_a_pass(tmp_path):
    path = report(tmp_path, omit="test_ui_and_batch[F01]", status="system-out")
    assert missing_cases(path) == []


@pytest.mark.parametrize("status", ["skipped", "failure", "error"])
def test_conflicting_outcome_is_not_a_clean_pass(tmp_path, status):
    path = report(tmp_path)
    xml = ET.parse(path)
    name = "test_ui_and_batch[A03]"
    node = ET.SubElement(xml.getroot(), "testcase", name=name, classname=BROWSER)
    ET.SubElement(node, status)
    xml.write(path)
    assert missing_cases(path) == [name]
