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
_RELEASE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release.yml"
_VALIDATE = _REPO_ROOT / "scripts" / "release" / "validate.py"
_TEMPLATES_DIR = _REPO_ROOT / "infrastructure" / "cloudformation"

SCRIPTS_ROOT = _REPO_ROOT / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

# Local modules
from release import evidence  # noqa: E402
from release.artifact_guard import ALLOWED_ARTIFACT_NAMES  # noqa: E402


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
            "administrators cannot bypass the environment's protection rule",
            "reviews the evidence comment, the teardown and account-verification result, and the dry-run artifacts",
            "the evidence comment must be posted on one of them",
            "Keep inventories off public issues",
        ):
            self.assertIn(phrase, self.sequence)

    def test_known_leftovers_are_deleted_not_allowed_to_remain(self) -> None:
        self.assertIn("by hand, verify that it is gone", self.sequence)
        self.assertNotIn("known leftovers that have an open public issue", self.sequence)
        self.assertIn("A KMS key in `PendingDeletion` counts as removed", self.sequence)

    def test_inventory_covers_every_template_resource_category(self) -> None:
        # Each category maps the CloudFormation types that fall under it to the
        # wording the inventory list must contain. A new resource type in the
        # templates fails this test until the inventory list covers it.
        covered = {
            "AWS::IAM::Role": "IAM roles",
            "AWS::S3::Bucket": "S3 buckets",
            "AWS::S3::BucketPolicy": "S3 buckets",
            "AWS::S3Vectors::VectorBucket": "S3 Vectors vector buckets",
            "AWS::S3Vectors::Index": "indexes",
            "AWS::Logs::LogGroup": "CloudWatch log groups",
            "AWS::CloudWatch::Alarm": "alarms",
            "AWS::Bedrock::KnowledgeBase": "Bedrock Knowledge Bases",
            "AWS::Bedrock::DataSource": "data sources",
            "AWS::Bedrock::Guardrail": "Guardrails",
            "AWS::Bedrock::GuardrailVersion": "Guardrails",
            "AWS::ECR::Repository": "ECR repositories",
            "AWS::ECS::ExpressGatewayService": "ECS Express service",
            "AWS::Cognito::UserPool": "Cognito user pool",
            "AWS::Cognito::UserPoolClient": "Cognito user pool",
            "AWS::Cognito::UserPoolGroup": "Cognito user pool",
            "AWS::DynamoDB::Table": "DynamoDB table",
            "AWS::WAFv2::WebACL": "WAF web ACL",
            "AWS::WAFv2::WebACLAssociation": "WAF web ACL",
            "AWS::CloudTrail::Trail": "CloudTrail trail",
            "AWS::SNS::Topic": "SNS topic",
            "AWS::KMS::Key": "KMS keys",
            "AWS::KMS::Alias": "aliases",
            "AWS::CloudFormation::WaitConditionHandle": "CloudFormation stacks",
        }
        types: set[str] = set()
        for template in _TEMPLATES_DIR.glob("*.yaml"):
            types.update(
                re.findall(r"Type:\s*['\"]?(AWS::[A-Za-z0-9]+::[A-Za-z0-9]+)", template.read_text(encoding="utf-8"))
            )
        self.assertTrue(types)
        self.assertEqual(sorted(types - covered.keys()), [], "add the new resource types to the step 6 inventory list")
        for wording in set(covered.values()):
            self.assertIn(wording, self.sequence)
        for wording in ("managed prompts", "AgentCore runtimes and memories", "CodeBuild projects"):
            self.assertIn(wording, self.sequence)
        self.assertIn("IAM is global", self.sequence)

    def test_teardown_attestation_is_recorded_as_an_accepted_risk(self) -> None:
        self.assertIn(
            "the teardown attestation is evidence prose that the manifest digest does not bind",
            self.sequence,
        )

    def test_no_undefined_preflight_step(self) -> None:
        self.assertNotIn("the preflight", self.sequence)


class PublishedReleaseVerificationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sequence = _section(_RELEASING.read_text(encoding="utf-8"), "Release sequence")

    def test_verification_pins_the_repository(self) -> None:
        self.assertIn(
            "REPO=aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows",
            self.sequence,
        )
        self.assertIn('gh release verify "$TAG" -R "$REPO"', self.sequence)
        self.assertIn('gh release verify-asset "$TAG" "$f" -R "$REPO"', self.sequence)

    def test_verification_covers_every_published_asset(self) -> None:
        loop = re.search(r"for f in ([^;]+); do", self.sequence)
        self.assertIsNotNone(loop)
        self.assertEqual(set(loop.group(1).split()), set(ALLOWED_ARTIFACT_NAMES))
        self.assertIn("sha256sum -c SHA256SUMS", self.sequence)

    def test_verification_checks_the_manifest_tag_and_commit(self) -> None:
        self.assertIn('print(m["tag"], m["commit"])', self.sequence)
        self.assertIn("A read-back failed after publication", self.sequence)


class CrossReferenceTest(unittest.TestCase):
    def test_evidence_section_names_the_teardown_step_by_its_title(self) -> None:
        text = _RELEASING.read_text(encoding="utf-8")
        evidence_section = _section(text, "Evidence comment format")
        sequence = _section(text, "Release sequence")
        for title in ("Tear down and verify the account", "Post the evidence comment"):
            self.assertIn(f'"{title}" step', evidence_section)
            self.assertIn(f"**{title}", sequence)
        self.assertNotRegex(evidence_section, r"step \d+ of \"Release sequence\"")


class DocMatchesCodeTest(unittest.TestCase):
    """Tie the lessons in the doc to the workflow and validator they describe."""

    def test_publish_job_runs_in_the_release_environment(self) -> None:
        workflow = _RELEASE_WORKFLOW.read_text(encoding="utf-8")
        publish = re.search(r"^  publish:\n(.*?)(?=^  [a-z_-]+:\n|\Z)", workflow, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(publish)
        self.assertRegex(publish.group(1), r"(?m)^    environment: release$")

    def test_validator_excludes_skipped_runs_before_picking_the_latest(self) -> None:
        source = _VALIDATE.read_text(encoding="utf-8")
        exclusion = source.index('run.get("conclusion") != "skipped"')
        latest = source.index("latest = max(non_skipped")
        self.assertLess(exclusion, latest)
        self.assertIn('_require(latest.get("status") == "completed"', source)

    def test_validator_reads_release_notes_from_the_documented_path(self) -> None:
        source = _VALIDATE.read_text(encoding="utf-8")
        self.assertIn('repo_root / "docs" / "releases" / f"{tag}.md"', source)
        sequence = _section(_RELEASING.read_text(encoding="utf-8"), "Release sequence")
        self.assertIn("`docs/releases/<tag>.md`", sequence)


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
