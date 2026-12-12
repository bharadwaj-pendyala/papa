"""JUnit XML with one test case per input. Only a failed grade gate is a failure."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from ..models import Run
from .common import LineIndex, gate_message, gate_rule

# ElementTree escapes markup, but XML 1.0 also forbids some characters outright.
_INVALID_XML = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def render(run: Run, *, color: bool = False, width: int = 80, details: bool = True,
           show_all: bool = False) -> str:
    suite = ET.Element(
        "testsuite", name="papa",
        tests=str(len(run.analyses) + len(run.errors) + len(run.skipped)),
        failures=str(sum(a.score.verdict == "fail" for a in run.analyses)),
        errors=str(len(run.errors)), skipped=str(len(run.skipped)),
    )

    def testcase(path: str) -> ET.Element:
        path = _INVALID_XML.sub("\ufffd", path)
        return ET.SubElement(suite, "testcase", classname="papa", name=path, file=path)

    for analysis in run.analyses:
        case = testcase(analysis.path)
        score = analysis.score
        if score.verdict == "fail":
            message = gate_message(score)
            ET.SubElement(case, "failure", type=gate_rule(score), message=message).text = message
        if analysis.findings:
            index = LineIndex(analysis.source)
            lines = []
            for finding in analysis.findings:
                line, col = index.line_col(finding.start)
                lines.append(f"{line}:{col} [{finding.category}] {finding.message}")
            ET.SubElement(case, "system-out").text = "\n".join(lines)
    for path, reason in run.skipped:
        ET.SubElement(testcase(path), "skipped", message=reason)
    for path, message in run.errors:
        ET.SubElement(testcase(path), "error", type="input", message=message).text = message

    # CI can drop a repeated name. Reserve real labels such as "guide.md (2)" first.
    reserved = {case.attrib["name"] for case in suite}
    counts: dict[str, int] = {}
    for case in suite:
        name = case.attrib["name"]
        n = counts.get(name, 0) + 1
        if n > 1:
            while f"{name} ({n})" in reserved:
                n += 1
            case.set("name", f"{name} ({n})")
        counts[name] = n

    ET.indent(suite)
    return _INVALID_XML.sub("\ufffd", ET.tostring(suite, encoding="unicode")) + "\n"
