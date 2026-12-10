"""Behavior tests for scripts/infrastructure/ensure-dynamodb-kms-key.sh (#842).

The first deployment in a Region where the account had never used DynamoDB
failed on ``CostReportSnapshotTable``: the table creation itself created the AWS
managed key ``alias/aws/dynamodb``, and DynamoDB's KMS validation ran before the
new key was visible, so the base stack rolled back. deploy.sh now runs this
helper before the base stack, where DescribeKey on the predefined alias creates
the key and the helper waits for it.

These tests run the helper against a stateful fake ``aws`` command that answers
only the expected KMS calls and fails any other, so a changed request fails a
test. Nothing here uses credentials or cloud resources.

The pre-warm is best effort: every AWS failure must warn and exit 0, because a
deployment that worked before this step existed must keep working.

Static checks at the end keep the helper ahead of the base stack deploy in both
deployment paths (scripts/deploy.sh and Deploy-GameAgent.ps1).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPOSITORY_ROOT / "scripts" / "infrastructure" / "ensure-dynamodb-kms-key.sh"
DEPLOY_SH = REPOSITORY_ROOT / "scripts" / "deploy.sh"
DEPLOY_PS1 = REPOSITORY_ROOT / "scripts" / "powershell" / "Public" / "Deploy-GameAgent.ps1"
POWERSHELL_HELPER = (
    REPOSITORY_ROOT / "scripts" / "powershell" / "Private" / "Initialize-GameAgentDynamoDbKmsKey.ps1"
)

ALIAS = "alias/aws/dynamodb"
KEY_ID = "1234abcd-12ab-34cd-56ef-1234567890ab"
SYNTHETIC_ARN = f"arn:aws:kms:us-west-2:123456789012:key/{KEY_ID}"

FAKE_AWS = r"""
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_STATE"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
state["calls"].append(args)

ALIAS = "alias/aws/dynamodb"


def finish(code=0, out="", err=""):
    state_path.write_text(json.dumps(state))
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    sys.exit(code)


def describe(key_reference, field):
    return ["kms", "describe-key", "--key-id", key_reference, "--region", "us-west-2",
            "--query", "KeyMetadata.%s" % field, "--output", "text"]


if args == describe(ALIAS, "KeyId"):
    if state["alias_error"]:
        finish(254, err=state["alias_error"])
    finish(out=state["alias_key_id"])
elif args == describe(state["alias_key_id"], "KeyState"):
    replies = state["replies"]
    # The last reply repeats, so a one-element list answers every poll.
    reply = replies[0] if len(replies) == 1 else replies.pop(0)
    if reply.get("error"):
        finish(254, err=reply["error"])
    finish(out=reply["state"])
else:
    finish(2, err="fake aws: unexpected call %r" % (args,))
"""

NOT_FOUND = (
    "An error occurred (NotFoundException) when calling the DescribeKey operation: "
    f"Key '{SYNTHETIC_ARN}' does not exist"
)
ACCESS_DENIED = (
    "An error occurred (AccessDeniedException) when calling the DescribeKey operation: "
    f"User: {SYNTHETIC_ARN} is not authorized to perform: kms:DescribeKey"
)

DESCRIBE = ["kms", "describe-key"]


class EnsureDynamoDbKmsKey(unittest.TestCase):
    """ensure-dynamodb-kms-key.sh, run by deploy.sh before Step 1."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "aws"
        fake.write_text(f"#!{sys.executable}\n{FAKE_AWS.lstrip()}", encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        # A fake sleep records each wait instead of sleeping.
        self.sleeps_path = self.tmp / "sleeps.txt"
        fake_sleep = self.bin / "sleep"
        fake_sleep.write_text(f'#!/bin/sh\necho "$1" >> "{self.sleeps_path}"\n', encoding="utf-8")
        fake_sleep.chmod(fake_sleep.stat().st_mode | stat.S_IXUSR)
        self.state_path = self.tmp / "state.json"
        self.write_state()

    def write_state(
        self,
        *,
        alias_error: str = "",
        alias_key_id: str = KEY_ID,
        replies: list[dict[str, str]] | None = None,
    ) -> None:
        state = {
            "calls": [],
            "alias_error": alias_error,
            "alias_key_id": alias_key_id,
            "replies": replies if replies is not None else [{"state": "Enabled"}],
        }
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def calls(self) -> list[list[str]]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))["calls"]

    def key_references(self) -> list[str]:
        """The --key-id of each call, in order."""
        return [call[call.index("--key-id") + 1] for call in self.calls()]

    def sleeps(self) -> list[str]:
        if not self.sleeps_path.exists():
            return []
        return self.sleeps_path.read_text(encoding="utf-8").split()

    def run_script(self, *, poll: str = "0") -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.pathsep.join((str(self.bin), "/usr/bin", "/bin")),
            "HOME": str(self.tmp),
            "FAKE_STATE": str(self.state_path),
            "AWS_REGION": "us-west-2",
        }
        if poll is not None:
            env["GBAW_DYNAMODB_KMS_POLL_SECONDS"] = poll
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )

    def test_the_alias_is_described_first_so_kms_creates_the_managed_key(self) -> None:
        result = self.run_script(poll="3")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # The alias read creates the key; the key's own ID confirms it is readable.
        self.assertEqual(self.key_references(), [ALIAS, KEY_ID])
        self.assertEqual([call[:2] for call in self.calls()], [DESCRIBE, DESCRIBE])
        # An already-available key costs no wait.
        self.assertEqual(self.sleeps(), [])
        self.assertIn("✅ AWS managed DynamoDB key ready", result.stdout)

    def test_a_key_that_is_not_visible_yet_is_polled_until_it_reports_enabled(self) -> None:
        self.write_state(
            replies=[{"error": NOT_FOUND}, {"error": NOT_FOUND}, {"state": "Enabled"}]
        )

        result = self.run_script(poll="2")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.key_references(), [ALIAS, KEY_ID, KEY_ID, KEY_ID])
        self.assertEqual(self.sleeps(), ["2", "2"])
        self.assertIn("✅ AWS managed DynamoDB key ready", result.stdout)

    def test_an_arn_from_the_alias_read_is_accepted(self) -> None:
        self.write_state(alias_key_id=SYNTHETIC_ARN)

        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.key_references(), [ALIAS, SYNTHETIC_ARN])
        self.assertIn("✅ AWS managed DynamoDB key ready", result.stdout)

    def test_a_denied_alias_read_warns_and_continues_without_polling(self) -> None:
        self.write_state(alias_error=ACCESS_DENIED)

        result = self.run_script(poll="3")

        # Best effort: a deployment that worked before this step must keep working.
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.key_references(), [ALIAS])
        self.assertEqual(self.sleeps(), [])
        self.assertIn(f"⚠  Could not read {ALIAS} (AccessDeniedException); continuing.", result.stderr)
        self.assertIn("Allow kms:DescribeKey for this identity", result.stderr)
        self.assertNotIn(SYNTHETIC_ARN, result.stdout + result.stderr)
        self.assertNotIn("ready", result.stdout)

    def test_a_key_that_never_reports_enabled_warns_after_bounded_checks(self) -> None:
        self.write_state(replies=[{"error": NOT_FOUND}])

        result = self.run_script(poll="3")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.key_references(), [ALIAS] + [KEY_ID] * 10)
        # Nine waits between ten checks: at most ~27s, inside the ~30s budget.
        self.assertEqual(self.sleeps(), ["3"] * 9)
        self.assertIn(
            "⚠  The AWS managed DynamoDB key was not Enabled after 10 checks (NotFoundException); continuing.",
            result.stderr,
        )
        self.assertNotIn(SYNTHETIC_ARN, result.stdout + result.stderr)
        self.assertNotIn("ready", result.stdout)

    def test_a_key_state_other_than_enabled_is_reported_and_continues(self) -> None:
        self.write_state(replies=[{"state": "PendingDeletion"}])

        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not Enabled after 10 checks (PendingDeletion)", result.stderr)

    def test_an_alias_read_that_is_not_a_key_id_is_never_passed_back_to_the_cli(self) -> None:
        for value in ("", "None", "alias/aws/dynamodb", "$(id)", "1234abcd-12ab-34cd-56ef"):
            with self.subTest(value=value):
                self.write_state(alias_key_id=value)

                result = self.run_script()

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.key_references(), [ALIAS])
                self.assertIn(f"⚠  {ALIAS} did not resolve to a key ID; continuing.", result.stderr)

    def test_an_invalid_poll_interval_is_refused_before_any_call(self) -> None:
        for value in ("31", "-1", "abc", "1.5", " 5", "1000"):
            with self.subTest(value=value):
                self.write_state()

                result = self.run_script(poll=value)

                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])
                self.assertIn(
                    "GBAW_DYNAMODB_KMS_POLL_SECONDS must be an integer from 0 to 30", result.stdout
                )

    def test_the_poll_interval_defaults_to_three_seconds(self) -> None:
        self.write_state(replies=[{"error": NOT_FOUND}, {"state": "Enabled"}])

        env = {
            "PATH": os.pathsep.join((str(self.bin), "/usr/bin", "/bin")),
            "HOME": str(self.tmp),
            "FAKE_STATE": str(self.state_path),
            "AWS_REGION": "us-west-2",
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.sleeps(), ["3"])


class BaseDeployOrdering(unittest.TestCase):
    """Both deployment paths pre-warm the key before the base stack deploy."""

    def test_deploy_sh_runs_the_helper_before_the_base_stack(self) -> None:
        text = DEPLOY_SH.read_text(encoding="utf-8")
        step1 = text.index("# Step 1: Deploy base infrastructure")
        base_template = text.index("01-base-infrastructure.yaml", step1)
        base_deploy = text.rindex("aws cloudformation deploy", step1, base_template)
        helper = text.find('infrastructure/ensure-dynamodb-kms-key.sh"', step1, base_deploy)

        self.assertNotEqual(
            helper, -1, "deploy.sh must pre-warm the DynamoDB KMS key inside Step 1, before the base deploy"
        )
        # The region the rest of the script uses reaches the helper.
        self.assertIn('AWS_REGION="$AWS_REGION" bash "$SCRIPT_DIR/infrastructure/ensure-dynamodb-kms-key.sh"', text)

    def test_deploy_ps1_initializes_the_key_before_the_base_stack(self) -> None:
        text = DEPLOY_PS1.read_text(encoding="utf-8")
        step1 = text.index("Step 1: Deploying base infrastructure")
        base_deploy = text.index('Deploy-Stack -StackName "$ProjectName-infrastructure"', step1)
        helper = text.find("Initialize-GameAgentDynamoDbKmsKey", step1, base_deploy)

        self.assertNotEqual(
            helper, -1, "Deploy-GameAgent must pre-warm the DynamoDB KMS key before the base Deploy-Stack"
        )
        call = text[helper:base_deploy]
        self.assertIn("-Region $Region", call)
        self.assertIn("-PollSeconds $env:GBAW_DYNAMODB_KMS_POLL_SECONDS", call)
        self.assertRegex(text[step1:helper], r"New-GameAgentAwsInvoker -ProfileArgs \$profileArgs")

    def test_both_paths_share_the_alias_bounds_and_best_effort_posture(self) -> None:
        shell = SCRIPT.read_text(encoding="utf-8")
        powershell = POWERSHELL_HELPER.read_text(encoding="utf-8")
        for text in (shell, powershell):
            self.assertIn("alias/aws/dynamodb", text)
            self.assertIn("Enabled", text)
            self.assertIn("kms:DescribeKey", text)
        self.assertRegex(shell, r"validate_seconds GBAW_DYNAMODB_KMS_POLL_SECONDS \"\$KMS_POLL_SECONDS\" 30")
        self.assertRegex(shell, r"KMS_POLL_ATTEMPTS=10\b")
        self.assertRegex(powershell, re.escape("[int]$PollAttempts = 10"))
        self.assertRegex(powershell, re.escape("GBAW_DYNAMODB_KMS_POLL_SECONDS must be an integer from 0 to 30"))

    def test_the_snapshot_table_keeps_sse_enabled(self) -> None:
        """The fix must not change the reviewed encryption posture (#842)."""
        template = (
            REPOSITORY_ROOT / "infrastructure" / "cloudformation" / "01-base-infrastructure.yaml"
        ).read_text(encoding="utf-8")
        table = template.index("CostReportSnapshotTable:")
        properties = template[table : template.index("Tags:", table)]
        self.assertRegex(properties, r"SSESpecification:\s*\n\s+SSEEnabled: true")


if __name__ == "__main__":
    unittest.main()
