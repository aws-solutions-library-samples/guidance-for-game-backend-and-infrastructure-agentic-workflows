"""Behavior tests for scripts/check_commit_identity.py.

Each test builds a throwaway git repository with synthetic identities, runs the
check as CI does, and asserts on its exit status and output. The workflow test
checks that test.yml runs the check on every event that can put a commit on
main, against the right commit range.
"""

from __future__ import annotations

# Standard library
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT_ROOT / "scripts" / "check_commit_identity.py"
WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "test.yml"

CLEAN = "dev.user@example.com"
NON_ROUTABLE = "dev.user@local"


class _RepositoryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.repository = Path(self._directory.name)
        self._git("init", "-q", "-b", "main")
        self.base = self.commit("base")

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _git(self, *args: str, env: dict[str, str] | None = None) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.repository), *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        return result.stdout.strip()

    def commit(self, message: str, author: str = CLEAN, committer: str = CLEAN) -> str:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Dev User",
            "GIT_AUTHOR_EMAIL": author,
            "GIT_COMMITTER_NAME": "Dev User",
            "GIT_COMMITTER_EMAIL": committer,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self._git("commit", "-q", "--allow-empty", "-m", message, env=env)
        return self._git("rev-parse", "HEAD")

    def check(self, base: str, head: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--repository", str(self.repository), "--base", base, "--head", head],
            capture_output=True,
            text=True,
        )


class CommitIdentityCheckTests(_RepositoryTestCase):
    def test_a_clean_range_passes(self) -> None:
        head = self.commit("clean change")
        result = self.check(self.base, head)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 commit(s) checked", result.stdout)

    def test_a_non_routable_author_fails_without_printing_the_email(self) -> None:
        bad = self.commit("change", author=NON_ROUTABLE)
        result = self.check(self.base, bad)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"::error::Commit {bad[:12]}: author email ends in @local", result.stdout)
        self.assertNotIn(NON_ROUTABLE, result.stdout)
        self.assertIn("git commit --amend --reset-author", result.stdout)

    def test_a_non_routable_committer_fails(self) -> None:
        bad = self.commit("change", committer=NON_ROUTABLE)
        result = self.check(self.base, bad)
        self.assertEqual(result.returncode, 1)
        self.assertIn("committer email ends in @local", result.stdout)
        self.assertNotIn("author email ends", result.stdout)

    def test_a_non_routable_co_author_trailer_fails(self) -> None:
        bad = self.commit("squash\n\nBody text.\n\nCo-authored-by: Some Tool <tool@local>")
        result = self.check(self.base, bad)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Co-authored-by trailer ends in @local", result.stdout)

    def test_the_match_ignores_case(self) -> None:
        bad = self.commit("change", author="DEV.USER@LOCAL")
        self.assertEqual(self.check(self.base, bad).returncode, 1)

    def test_lookalike_domains_pass(self) -> None:
        self.commit("one", author="dev@localhost", committer="dev@locale")
        head = self.commit("two\n\nCo-authored-by: Other <other@localhost>")
        result = self.check(self.base, head)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_every_commit_in_the_range_is_checked(self) -> None:
        bad = self.commit("bad first", author=NON_ROUTABLE)
        head = self.commit("clean on top")
        result = self.check(self.base, head)
        self.assertEqual(result.returncode, 1)
        self.assertIn(bad[:12], result.stdout)
        self.assertIn("2 commit(s) checked", result.stdout)

    def test_commits_before_the_base_are_not_checked(self) -> None:
        old_bad = self.commit("already on main", author=NON_ROUTABLE)
        head = self.commit("clean change")
        self.assertEqual(self.check(old_bad, head).returncode, 0)

    def test_an_all_zero_base_checks_only_the_head_commit(self) -> None:
        self.commit("older", author=NON_ROUTABLE)
        head = self.commit("clean head")
        result = self.check("0" * 40, head)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 commit(s) checked", result.stdout)

    def test_an_empty_range_passes(self) -> None:
        self.assertEqual(self.check(self.base, self.base).returncode, 0)

    def test_an_unreadable_range_fails_closed(self) -> None:
        result = self.check(self.base, "f" * 40)
        self.assertEqual(result.returncode, 2)
        self.assertIn("::error::Could not read the commit range", result.stdout)


class CommitIdentityWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        match = re.search(r"^  commit-identity:\n(?P<body>(?:^(?: {4,}.*|\s*)\n)+)", text, re.MULTILINE)
        self.assertIsNotNone(match, "test.yml has no commit-identity job")
        self.job = match.group("body")
        self.workflow = text

    def test_the_job_runs_on_every_event_that_can_reach_main(self) -> None:
        for trigger in ("pull_request:", "merge_group:", "push:"):
            self.assertRegex(self.workflow, rf"(?m)^  {trigger}")
        self.assertIn("if: github.event_name != 'schedule'", self.job)
        self.assertNotIn("paths", self.job)
        self.assertNotIn("needs:", self.job)

    def test_the_job_checks_the_range_for_each_event(self) -> None:
        for expression in (
            "github.event.pull_request.base.sha",
            "github.event.pull_request.head.sha",
            "github.event.merge_group.base_sha",
            "github.event.merge_group.head_sha",
            "github.event.before",
            "github.event.after",
        ):
            self.assertIn(expression, self.job)
        self.assertIn("fetch-depth: 0", self.job)
        self.assertIn("python3 scripts/check_commit_identity.py", self.job)

    def test_event_values_reach_the_script_through_the_environment(self) -> None:
        run_lines = [line for line in self.job.splitlines() if "check_commit_identity.py" in line]
        self.assertTrue(run_lines)
        for line in run_lines:
            self.assertNotIn("${{", line)


if __name__ == "__main__":
    unittest.main()
