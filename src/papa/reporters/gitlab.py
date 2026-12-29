"""GitLab Code Quality findings for merge request diffs."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from pathlib import Path

from ..models import Run
from .common import LineIndex, gate_message, gate_rule


def render(run: Run, *, color: bool = False, width: int = 80, details: bool = True,
           show_all: bool = False) -> str:
    results = []
    for analysis in run.analyses:
        path = Path(os.path.relpath(analysis.path)).as_posix()
        score = analysis.score
        if score.verdict == "fail":
            results.append(_issue(path, 1, gate_rule(score), gate_message(score), "major"))

        index = LineIndex(analysis.source)
        occurrences = Counter()
        for finding in analysis.findings:
            line, _ = index.line_col(finding.start)
            severity = "info" if finding.severity == "info" else "minor"
            # Moving a paragraph should keep its findings. GitLab folds identical fingerprints.
            text = analysis.source[finding.start:finding.end]
            key = (finding.category, text)
            occurrences[key] += 1
            results.append(_issue(path, line, finding.category, finding.message, severity,
                                  text, occurrences[key]))
    return json.dumps(results, ensure_ascii=False, indent=2) + "\n"


def _issue(path: str, line: int, rule: str, message: str, severity: str,
           text: str = "", occurrence: int = 1) -> dict:
    identity = json.dumps(["papa", path, rule, text, occurrence])
    return {
        "description": message,
        "check_name": rule,
        "fingerprint": hashlib.sha256(identity.encode()).hexdigest(),
        "severity": severity,
        "location": {"path": path, "lines": {"begin": line}},
    }
