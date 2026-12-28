#!/usr/bin/env python3
"""Keep the release process in docs/RELEASING.md and the notes template complete.

Issue #856: `v0.1.0` was published before its validation deployment was torn
down, and the teardown afterwards found a partial-teardown bug. These tests fail
if the required teardown step or a recorded release lesson is dropped, or if the
documented evidence schema drifts from the validator.
"""

from __future__ import annotations

# Standard library
import json
import re
import sys
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RELEASING = _REPO_ROOT / "docs" / "RELEASING.md"
_TEMPLATE = _REPO_ROOT / "docs" / "releases" / "TEMPLATE.md"

SCRIPTS_ROOT = _REPO_ROOT / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

# Local modules
from release import evidence  # noqa: E402


def _normalized(path: Path) -> str:
    """Return the file text with runs of whitespace collapsed to one space."""
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))


def _section(text: str, heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"docs/RELEASING.md has no '## {heading}' section")
    return re.sub(r"\s+", " ", match.group(1))


class ReleaseSequenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sequence = _section(_RELEASING.read_text(encoding="utf-8"), "Release sequence")

    def test_teardown_and_account_verification_are_required_before_evidence(self) -> None:
        for phrase in (
            "Tear down and verify the account (required)",
            "Before the evidence comment is posted",
            "in its deployment Region",
            "The inventory comparison is the pass condition, not the teardown script's exit status or summary.",
        ):
            self.assertIn(phrase, self.sequence)

    def test_teardown_step_comes_before_the_evidence_step(self) -> None:
        self.assertLess(
            self.sequence.index("Tear down and verify the account"),
            self.sequence.index("Post the evidence comment"),
        )

    def test_v0_1_0_lessons_are_recorded(self) -> None:
        for phrase in (
            "cannot name the release commit",
            "except the release's own tracking issues",
            "no other pull request merges into `main` during the freeze",
            "Wait for the push run on the release commit.",
            "Publishing needs a second maintainer.",
            "`gh release verify <tag>`",
            "`gh release verify-asset <tag> <file>`",
        ):
            self.assertIn(phrase, self.sequence)


class EvidenceSchemaDocTest(unittest.TestCase):
    def test_documented_example_matches_the_validator(self) -> None:
        section = re.search(
            r"^## Evidence comment format\n.*?```json\n(.*?)\n```",
            _RELEASING.read_text(encoding="utf-8"),
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(section)
        example = json.loads(section.group(1))
        self.assertEqual(example["schema_version"], evidence.EVIDENCE_SCHEMA_VERSION)
        self.assertEqual(tuple(example["gates"]), evidence.REQUIRED_GATES)


class ReleaseNotesTemplateTest(unittest.TestCase):
    def test_template_says_the_notes_cannot_name_the_release_commit(self) -> None:
        text = _normalized(_TEMPLATE)
        self.assertIn("the notes cannot name that commit", text)
        self.assertIn("Name the validated Region", text)


if __name__ == "__main__":
    unittest.main()
