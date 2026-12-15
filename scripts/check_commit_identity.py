#!/usr/bin/env python3
"""Fail when a commit range carries a non-routable ``@local`` identity.

A squash merge credits every other author on the branch with a
``Co-authored-by`` trailer, whatever the squash message setting. One commit made
with a placeholder identity such as ``someone@local`` therefore puts that
identity on ``main`` for good, and history cannot be rewritten to remove it.

This check reads every commit in ``BASE..HEAD`` and fails when any of them has:

- an author email that ends in ``@local``;
- a committer email that ends in ``@local``; or
- a ``Co-authored-by`` trailer whose email ends in ``@local``.

CI runs it on pull requests (the branch's own commits), on merge-queue groups
(the exact squash commit that lands on ``main``) and on pushes to ``main``.
Only commit IDs and the failing field are printed, never the email itself.

Exit status: 0 when the range is clean, 1 when any commit fails, 2 when the
range cannot be read (for example, a missing commit). A range that cannot be
read fails closed.
"""

from __future__ import annotations

# Standard library
import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Sequence

ZERO_SHA = "0" * 40
NON_ROUTABLE_EMAIL = re.compile(r"@local$", re.IGNORECASE)
CO_AUTHOR_TRAILER = re.compile(r"^\s*Co-authored-by:.*<([^<>]*)>\s*$", re.IGNORECASE | re.MULTILINE)

# git log fields: full SHA, author email, committer email, raw body.
_FIELD_SEPARATOR = "\x1f"
_RECORD_SEPARATOR = "\x1e"
_LOG_FORMAT = _FIELD_SEPARATOR.join(("%H", "%ae", "%ce", "%B")) + _RECORD_SEPARATOR

RECOVERY = """\
How to fix it:
  1. Set an identity GitHub can route, such as your no-reply address:
       git config user.email "<id>+<login>@users.noreply.github.com"
  2. Rewrite the flagged commits with that identity:
       git rebase -r --exec 'git commit --amend --reset-author --no-edit --allow-empty' origin/main
  3. Remove any Co-authored-by trailer that names an @local address
     (git rebase -i origin/main, then reword).
  4. Push the branch again (git push --force-with-lease for a branch that is
     already on GitHub), or open a new branch from main with the corrected commits.
See CONTRIBUTING.md, "Commit identity"."""


class RangeError(RuntimeError):
    """The commit range could not be read."""


@dataclass(frozen=True)
class Violation:
    sha: str
    field: str


def _is_non_routable(email: str) -> bool:
    return bool(NON_ROUTABLE_EMAIL.search(email.strip()))


def find_violations(log_output: str) -> list[Violation]:
    """Return the identity violations in ``git log`` output made with ``_LOG_FORMAT``."""
    violations: list[Violation] = []
    for record in log_output.split(_RECORD_SEPARATOR):
        record = record.strip("\n")
        if not record:
            continue
        sha, author, committer, body = (record.split(_FIELD_SEPARATOR, 3) + ["", "", ""])[:4]
        if _is_non_routable(author):
            violations.append(Violation(sha, "author email"))
        if _is_non_routable(committer):
            violations.append(Violation(sha, "committer email"))
        if any(_is_non_routable(email) for email in CO_AUTHOR_TRAILER.findall(body)):
            violations.append(Violation(sha, "Co-authored-by trailer"))
    return violations


def read_range(base: str, head: str, repository: str = ".") -> str:
    """Return ``git log`` output for ``base..head`` (or only ``head`` with no usable base)."""
    if not head or head == ZERO_SHA:
        raise RangeError("no head commit was given")
    revisions = ["-1", head] if not base or base == ZERO_SHA else [f"{base}..{head}"]
    command = ["git", "-C", repository, "log", f"--format={_LOG_FORMAT}", *revisions]
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", "") or str(error)
        raise RangeError(detail.strip().splitlines()[0] if detail.strip() else "git log failed") from error
    return result.stdout


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="", help="exclusive base commit (empty or all zeros: check HEAD only)")
    parser.add_argument("--head", required=True, help="head commit to check")
    parser.add_argument("--repository", default=".", help="path to the git repository")
    args = parser.parse_args(argv)

    try:
        log_output = read_range(args.base, args.head, args.repository)
    except RangeError as error:
        print(f"::error::Could not read the commit range to check commit identities: {error}")
        return 2

    commit_count = sum(1 for record in log_output.split(_RECORD_SEPARATOR) if record.strip("\n"))
    violations = find_violations(log_output)
    if not violations:
        print(f"Commit identity check passed ({commit_count} commit(s) checked).")
        return 0

    for violation in violations:
        print(f"::error::Commit {violation.sha[:12]}: {violation.field} ends in @local")
    print()
    print(f"{len(violations)} identity problem(s) in {commit_count} commit(s) checked.")
    print("A squash merge would copy these identities onto main as Co-authored-by trailers.")
    print(RECOVERY)
    return 1


if __name__ == "__main__":
    sys.exit(main())
