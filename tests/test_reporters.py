import json
import xml.etree.ElementTree as ET

import pytest

from papa import analyze
from papa.models import Run
from papa.reporters import REPORTERS
from papa.reporters.common import LineIndex, gate_message


def _rescan(source: str, offset: int) -> tuple[int, int]:
    line = source.count("\n", 0, offset) + 1
    return line, offset - (source.rfind("\n", 0, offset) + 1) + 1


@pytest.mark.parametrize("source", ["", "one line", "a\nb\n", "\n\nx", "crlf\r\nline two\r\n", "é\nü ö\n"])
def test_line_index_agrees_with_a_rescan_at_every_offset(source):
    index = LineIndex(source)
    for offset in range(len(source) + 1):
        assert index.line_col(offset) == _rescan(source, offset)

PASSIVE_TWICE = "The plan was approved by the board.\nThe budget was cut.\n"


def _run(*analyses, errors=(), max_grade=None):
    return Run(analyses=list(analyses), skipped=[], errors=list(errors), max_grade=max_grade)


def test_junit_keeps_findings_advisory_and_counts_each_input_once():
    doc = analyze(PASSIVE_TWICE, path='docs/a & "b" <c>.md', max_grade=100)
    run = _run(doc, errors=[("missing.md", "missing <file> & bad\x00name")], max_grade=100)
    run.skipped.append(("code.md", "no prose found"))
    suite = ET.fromstring(REPORTERS["junit"](run))

    assert suite.tag == "testsuite" and suite.get("name") == "papa"
    assert [suite.get(k) for k in ("tests", "failures", "errors", "skipped")] == ["3", "0", "1", "1"]
    cases = {case.get("name"): case for case in suite.findall("testcase")}
    assert len(suite.findall("testcase")) == 3
    assert cases[doc.path].find("failure") is None
    output = cases[doc.path].findtext("system-out")
    assert output and doc.findings
    for finding in doc.findings:
        line, col = _rescan(doc.source, finding.start)
        assert f"{line}:{col}" in output and finding.message in output and finding.category in output
    error = cases["missing.md"].find("error")
    assert error is not None
    assert "missing <file> & bad\ufffdname" in (error.get("message", "") + (error.text or ""))
    assert cases["code.md"].find("skipped") is not None


def test_junit_reserves_real_names_before_numbering_duplicates_after_xml_cleanup():
    path = "docs/a\ufffd.md"
    run = _run(analyze(PASSIVE_TWICE, path="docs/a\x01.md"),
               errors=[("docs/a\x02.md", "missing"), (f"{path} (2)", "missing")])
    run.skipped.append((path, "no prose found"))
    cases = ET.fromstring(REPORTERS["junit"](run)).findall("testcase")
    assert [c.get("name") for c in cases] == [path, f"{path} (3)", f"{path} (4)", f"{path} (2)"]
    assert [c.get("file") for c in cases] == [path, path, path, f"{path} (2)"]


@pytest.mark.parametrize("options, rule", [
    ({"max_grade": 0}, "max-grade"),
    ({"baseline": 0, "max_regression": 0}, "max-regression"),
])
def test_junit_reports_the_failed_gate(options, rule):
    doc = analyze(PASSIVE_TWICE, path="docs/page.md", **options)
    suite = ET.fromstring(REPORTERS["junit"](_run(doc, max_grade=options.get("max_grade"))))
    assert suite.get("failures") == "1"
    failure = suite.find("testcase/failure")
    assert failure is not None and failure.get("type") == rule
    assert gate_message(doc.score) in (failure.get("message", "") + (failure.text or ""))


def _sarif(run):
    return json.loads(REPORTERS["sarif"](run))["runs"][0]


def test_sarif_uri_is_percent_encoded_and_relative():
    run = _run(analyze(PASSIVE_TWICE, path="docs/meeting notes.md"))
    uris = {r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for r in _sarif(run)["results"]}
    assert uris == {"docs/meeting%20notes.md"}


def test_sarif_absolute_path_becomes_a_file_uri():
    run = _run(analyze(PASSIVE_TWICE, path="/tmp/a b.md"))
    assert _sarif(run)["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "file:///tmp/a%20b.md"


def test_sarif_findings_are_warnings_and_only_the_gate_is_an_error():
    run = _run(analyze(PASSIVE_TWICE, path="a.md", max_grade=0), max_grade=0)
    levels = {r["ruleId"]: r["level"] for r in _sarif(run)["results"]}
    assert levels == {"max-grade": "error", "passive": "warning"}


def test_github_annotation_escapes_property_delimiters():
    out = REPORTERS["github"](_run(analyze(PASSIVE_TWICE, path="a,b:c%.md")))
    assert out.startswith("::warning file=a%2Cb%3Ac%25.md,line=1,")


def test_github_multiline_annotation_has_no_columns():
    source = "This sentence was\nwritten across two lines.\n"
    out = REPORTERS["github"](_run(analyze(source, path="a.txt", fmt="txt")))
    assert "line=1,endLine=2,title=papa passive::" in out


def test_github_reports_input_errors():
    out = REPORTERS["github"](_run(errors=[("missing.md", "no such file or directory")]))
    assert out == "::error file=missing.md,title=papa error::no such file or directory\n"


def test_markdown_escapes_table_breaking_text():
    source = "The value | of x was computed by `eval`.\n"
    out = REPORTERS["markdown"](_run(analyze(source, path="a|b.md")))
    assert "`a\\|b.md`" in out
    assert "| was computed |" in out


def test_markdown_caps_detailed_files():
    analyses = [analyze(PASSIVE_TWICE, path=f"f{i}.md") for i in range(25)]
    out = REPORTERS["markdown"](_run(*analyses))
    assert out.count("<details") == 20
    assert "5 more files with findings" in out
