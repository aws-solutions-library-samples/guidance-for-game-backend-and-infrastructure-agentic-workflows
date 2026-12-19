# Maintaining

This page is for maintainers: the members of the
`@aws-solutions-library-samples/game-agent-maintainers` team, which
`.github/CODEOWNERS` makes the owner of every file. It covers how a change
reaches `main`, how issues are labeled, and the repository settings the process
depends on. Contributors should start with [CONTRIBUTING.md](../CONTRIBUTING.md).

## How a change reaches `main`

1. Open a pull request against `main`. Write the title as a Conventional Commit
   with the description capitalized, for example
   `fix(teardown): Remove the GBAW_ Knowledge Base IDs the deployment writes`.
   The squash commit on `main` takes its subject from the pull request title
   and its body from the description, so keep both accurate and public
   ([public content rules](PUBLIC_CONTENT.md)).
2. Link the issue. Use `Closes #N` for each issue the pull request finishes,
   with one keyword per issue (`Closes #1. Closes #2.`), or `Part of #N` for a
   partial change.
3. Wait for the [required checks](#required-checks) and an approving
   [review](#review-rules).
4. Add the pull request to the merge queue with **Merge when ready** on the pull
   request page. The queue combines the change with the current `main`, runs
   the required checks on the result, and squash merges it. A branch that is
   behind `main` does not need updating first. The source branch is deleted
   after the merge.
5. Watch the Test Suite run on `main` that the merge starts. If a job fails on
   a change that cannot have caused it, rerun the failed jobs, and record a
   repeat failure in an issue.

Auto-merge is turned off, so `gh pr merge` fails. To queue a pull request from
the command line, use the `enqueuePullRequest` GraphQL mutation with the head
commit that was approved:

```bash
gh api graphql \
  -f query='mutation($id: ID!, $oid: GitObjectID!) {
    enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $oid}) {
      mergeQueueEntry { state position }
    }
  }' \
  -f id="$(gh pr view <number> --json id --jq .id)" \
  -f oid=<approved head commit SHA>
```

## Review rules

The `main branch baseline protection` ruleset lets a pull request merge only
when:

- a code owner, that is a member of game-agent-maintainers, has approved it;
- that approval came after the most recent push, because a push dismisses
  earlier approvals;
- every review conversation is resolved;
- no reviewer's latest review requests changes. An approval from one reviewer
  does not clear another reviewer's change request; that reviewer has to
  approve, or a maintainer has to dismiss the review.

Authors cannot approve their own pull requests, so a maintainer's pull request
needs another maintainer. The ruleset lets the game-agent-maintainers team
bypass these rules; keep that for emergencies.

## Required checks

The `main branch status checks` ruleset requires these checks on every pull
request and every merge-queue entry. A branch does not have to be current with
`main` for them to count.

| Check | Workflow |
|---|---|
| `backend-tests` | `.github/workflows/test.yml` |
| `frontend-tests` | `.github/workflows/test.yml` |
| `e2e-tests` | `.github/workflows/test.yml` |
| `powershell-tests (ubuntu-latest)` | `.github/workflows/test.yml` |
| `powershell-tests (windows-latest)` | `.github/workflows/test.yml` |
| `vulnerability-scan` | `.github/workflows/test.yml` |
| `commit-identity` | `.github/workflows/test.yml` |
| `codeql-required` | `.github/workflows/codeql.yml` |

`codeql-required` reports the combined result of the three
`codeql-analyze (...)` jobs. `vulnerability-alert` is not required.

The ruleset matches checks by name. Renaming or removing one of these jobs, or
changing the PowerShell matrix, leaves the ruleset waiting for a check that no
longer reports, and every pull request and queue entry stays blocked. Making a
new job required has the same need. Only a repository admin can edit the
ruleset, so for any of these changes:

1. Ask a repository admin to update the ruleset just before the change merges.
2. Update the table above in the same pull request.
   `scripts/test/test_maintaining_doc.py` fails when a check in the table is no
   longer reported by its workflow, or when that workflow stops running on
   `merge_group`. Without `merge_group`, queued merges would wait for the check
   forever.
3. After the merge, open pull requests need their branch updated from `main`
   so their checks report the new names.

## Issues, labels and the roadmap

Every issue and pull request gets exactly one label of each kind:

- **Priority:** `priority:p0` (most urgent) to `priority:p3`.
- **Area**, the part of the project that owns the work: `area:auth`,
  `area:backend`, `area:docs`, `area:frontend`, `area:infrastructure`,
  `area:integrations` or `area:operations`.
- **Type:** `bug`, `documentation`, `enhancement`, `security` or `tech-debt`.
  Use `security` only when the main result is a security control or fix. A
  documentation change stays `documentation` even when it explains security
  boundaries.

Other labels add detail. `blocked:dependency` means a linked blocking issue is
still open; remove it when the last one closes. `blocked:upstream` means the
work waits on an outside project. `needs-scope` means the work is not yet
defined. `dependencies`, `npm`, `python`, `github-actions` and `docker` come
from Dependabot.

A pull request copies the labels of the issue it closes. A Dependabot pull
request keeps its own labels and adds `tech-debt`, `priority:p3` and the area
that owns the package.

Maintainers plan work on the organization's **Game Agent Roadmap** project.
Every open issue and pull request is an item on it.

- **Issues** have Status, Priority, Effort, Target and Sequence. Lower Sequence
  numbers go first.
- **Pull requests** have Status and a Merge order, and copy Priority, Effort
  and Target from their issue.
- **Who is assigned:** work that is In Progress or In Review is assigned to the
  person doing it; Ready backlog stays unassigned.
- **What the project updates by itself:** an added item starts in Inbox, and a
  closed issue moves to Done. A merged pull request does not move, so set it to
  Done by hand.

## Releases

[RELEASING.md](RELEASING.md) covers the release process and the settings it
checks. To approve a release, you must be one of the `release` environment's
reviewers and must not be the person who started the run. Approving a release
needs no admin rights.

## Repository settings

Snapshot taken on 2026-12-17. Only a repository admin can change these
settings, and some of them are visible only to admins. Update this section when
a setting changes.

**Merging**

- Squash merging only. The commit title comes from the pull request title and
  the commit message from its description.
- Auto-merge is off. Branches are deleted after they merge.

**Rulesets**

| Ruleset | Applies to | What it does |
|---|---|---|
| `main branch baseline protection` | `main` | Blocks deleting `main` and force pushes to it. Applies the [review rules](#review-rules). Runs the merge queue with squash merges: the queue tests up to five entries at a time, merges an entry only when its checks pass, and fails an entry whose checks have not reported after 60 minutes. |
| `main branch status checks` | `main` | Requires the [required checks](#required-checks). |
| `release-tags` | `refs/tags/v*` | Blocks moving an existing release tag. |

Rulesets set by the organization's enterprise also apply, for example blocking
deletion, transfer and visibility changes of the repository. They cannot be
changed from this repository.

**Releases**

- Immutable releases are on.
- The `release` environment requires approval from one of its reviewers: two
  named maintainers and the game-agent-maintainers team.
- The person who started a run cannot approve it, and admins cannot bypass the
  approval.
- The environment accepts runs from `main` only.

**Security**

- Secret scanning and push protection are on, and Dependabot opens security
  updates.
- CodeQL runs from `.github/workflows/codeql.yml`; GitHub's default CodeQL
  setup is off.
- Private vulnerability reporting is off. Reports go through
  [SECURITY.md](../SECURITY.md).

**GitHub Actions**

- Any action may be used, but every action must be pinned to a full commit SHA.
- The default `GITHUB_TOKEN` is read-only, and workflows cannot approve pull
  requests.
- Workflow runs from outside contributors need a maintainer's approval before
  they start.
- The repository has no Actions secrets or variables, webhooks or deploy keys.

## Changes that need a repository admin

- Adding, renaming or removing a required check (see
  [Required checks](#required-checks)).
- Changing the review rules, the merge queue or the merge settings.
- Changing GitHub Actions or security settings.
- Changing the `release` environment, its reviewers, the `release-tags`
  ruleset or immutable releases.
- Giving people or teams access to the repository.

Ask an organization owner or a repository admin, and update
[Repository settings](#repository-settings) once the change is made.
