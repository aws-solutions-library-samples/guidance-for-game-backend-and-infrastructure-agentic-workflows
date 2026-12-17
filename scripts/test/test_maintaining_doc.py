#!/usr/bin/env python3
"""Keep the required-checks table in docs/MAINTAINING.md in step with the workflows.

The ``main branch status checks`` ruleset matches required checks by name, and
only a repository admin can edit it. When a workflow job behind a required check
is renamed or removed, the ruleset keeps waiting for the old name, so every pull
request and merge-queue entry stays blocked. These tests fail on such a change,
so its author updates the table and asks an admin to update the ruleset.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MAINTAINING = _REPO_ROOT / "docs" / "MAINTAINING.md"
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"


def _documented_checks() -> dict[str, str]:
    """Return {check name: workflow file name} from the '## Required checks' table."""
    text = _MAINTAINING.read_text(encoding="utf-8")
    section = re.search(r"^## Required checks\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    if section is None:
        raise AssertionError("docs/MAINTAINING.md has no '## Required checks' section")
    rows = re.findall(r"^\| `([^`]+)` \| `\.github/workflows/([^`]+)` \|", section.group(1), re.MULTILINE)
    return dict(rows)


def _jobs(workflow_text: str) -> dict[str, str]:
    """Split a workflow into {job id: job body}."""
    jobs_block = workflow_text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):[ \t]*$", jobs_block, flags=re.MULTILINE)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}


def _check_names(job_id: str, body: str) -> set[str]:
    """Return the check-run names a job reports, expanding a one-key matrix."""
    name_match = re.search(r"^    name:[ \t]*(.+?)[ \t]*$", body, re.MULTILINE)
    name = name_match.group(1).strip("'\"") if name_match else job_id
    matrix = re.search(
        r"^      matrix:[ \t]*\n(?:^ {8}#.*\n)*^ {8}([A-Za-z0-9_-]+):[ \t]*\[([^\]]*)\]",
        body,
        re.MULTILINE,
    )
    if matrix is None:
        return {name}
    key = matrix.group(1)
    values = [value.strip().strip("'\"") for value in matrix.group(2).split(",")]
    placeholder = "${{ matrix.%s }}" % key
    if placeholder in name:
        return {name.replace(placeholder, value) for value in values}
    return {f"{name} ({value})" for value in values}


def _reported_checks(workflow_file: str) -> set[str]:
    text = (_WORKFLOWS / workflow_file).read_text(encoding="utf-8")
    names: set[str] = set()
    for job_id, body in _jobs(text).items():
        names |= _check_names(job_id, body)
    return names


class RequiredChecksTableTests(unittest.TestCase):
    def test_the_table_lists_at_least_one_check(self) -> None:
        # A table the parser cannot read must fail, not pass on an empty list.
        self.assertTrue(_documented_checks(), "no rows found in the '## Required checks' table")

    def test_every_documented_check_is_reported_by_its_workflow(self) -> None:
        for check, workflow_file in sorted(_documented_checks().items()):
            with self.subTest(check=check):
                self.assertIn(
                    check,
                    _reported_checks(workflow_file),
                    f"{workflow_file} no longer reports '{check}'. The main branch status "
                    "checks ruleset still requires it, so ask a repository admin to update "
                    "the ruleset, then update docs/MAINTAINING.md.",
                )

    def test_every_workflow_with_a_required_check_runs_in_the_merge_queue(self) -> None:
        for workflow_file in sorted(set(_documented_checks().values())):
            with self.subTest(workflow=workflow_file):
                text = (_WORKFLOWS / workflow_file).read_text(encoding="utf-8")
                self.assertRegex(
                    text,
                    re.compile(r"^  merge_group:", re.MULTILINE),
                    f"{workflow_file} does not run on merge_group, so queued merges "
                    "would wait for its required checks forever.",
                )


if __name__ == "__main__":
    unittest.main()
