"""Behavior tests for scripts/teardown.sh's Region and summary (issue #854).

``AWS_REGION=$(aws configure get region || echo "us-west-2")`` overwrote an
exported Region with the profile's configured one, so a deployment made with
``AWS_REGION=<region>`` was torn down somewhere else: every stack reported as
not found, while Step 4 still deleted the AgentCore resources named in
``backend/.bedrock_agentcore.yaml`` and the script exited 0 with "teardown
completed successfully". Three things are checked here:

- The Region resolves as AWS_REGION, then AWS_DEFAULT_REGION, then the
  profile's configured Region, then us-west-2, the precedence deploy.sh and the
  infrastructure helpers use. The resolved Region reaches every ``aws`` call and
  both teardown helpers.
- A deployment state file whose runtime ARN names another Region stops the
  teardown before the first deletion.
- The closing summary reports the stacks found and deleted, and a run that
  deleted no stack while a deployment state existed exits non-zero instead of
  reporting success.

The script runs in a throwaway tree against offline ``aws``, ``yq``, ``jq`` and
``uv`` stubs ahead of PATH, so nothing here uses credentials or AWS resources.
All identifiers are synthetic.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEARDOWN_SH = PROJECT_ROOT / "scripts" / "teardown.sh"

ACCOUNT_ID = "123456789012"
RUNTIME_ID = "gameagentruntime-AbCdEf1234"
ALL_STACKS = (
    "game-agent-security",
    "game-agent-observability",
    "game-agent-frontend",
    "game-agent-guardrails",
    "game-agent-infrastructure",
    "game-agent-solution-tracking",
)
SUCCESS = "teardown completed successfully"

# Offline aws stub. It records every call, answers the reads teardown.sh makes,
# and reports a stack as existing only when STUB_EXISTING_STACKS names it.
AWS_STUB = f"""#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_AWS_LOG"

stack=""
previous=""
for argument in "$@"; do
    if [ "$previous" = "--stack-name" ]; then
        stack="$argument"
    fi
    previous="$argument"
done

case "$1 $2" in
    "configure get")
        # The real CLI reads only the config file and exits non-zero when the
        # profile has no Region, printing nothing.
        if [ -n "$STUB_CONFIGURED_REGION" ]; then
            printf '%s\\n' "$STUB_CONFIGURED_REGION"
        fi
        exit "${{STUB_CONFIGURE_EXIT:-0}}"
        ;;
    "sts get-caller-identity")
        printf '%s\\n' '{ACCOUNT_ID}'
        ;;
    "cloudformation describe-stacks")
        case " $STUB_EXISTING_STACKS " in
            *" $stack "*) printf '%s\\n' CREATE_COMPLETE ;;
            *) exit 254 ;;
        esac
        ;;
    "s3api head-bucket")
        exit 254
        ;;
    "bedrock-agentcore-control get-agent-runtime")
        # Already gone, so the deletion wait loop ends on its first poll.
        exit 254
        ;;
esac
exit 0
"""

YQ_STUB = """#!/bin/bash
case "$2" in
    *agent_arn*) printf '%s\\n' "${STUB_STATE_ARN:-null}" ;;
    *) printf '%s\\n' null ;;
esac
"""

# jq is only reached through the CloudTrail bucket path, which needs a bucket
# the aws stub never reports; the stub exists so the prerequisite check passes
# instead of trying to install jq.
TRUE_STUB = "#!/bin/bash\nexit 0\n"


def _helper_stub(name: str) -> str:
    return (
        "#!/bin/bash\n"
        f'printf \'{name}=%s\\n\' "${{AWS_REGION:-<unset>}}" >> "$STUB_HELPER_LOG"\n'
    )


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


class _TeardownTestCase(unittest.TestCase):
    """Runs the real teardown.sh in a throwaway tree with offline stubs."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gbaw-teardown-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        _write_executable(self.bin_dir / "aws", AWS_STUB)
        _write_executable(self.bin_dir / "yq", YQ_STUB)
        _write_executable(self.bin_dir / "jq", TRUE_STUB)
        _write_executable(self.bin_dir / "uv", TRUE_STUB)

        self.tree = self.root / "repo"
        (self.tree / "scripts" / "infrastructure").mkdir(parents=True)
        (self.tree / "backend").mkdir()
        self.script = self.tree / "scripts" / "teardown.sh"
        _write_executable(self.script, TEARDOWN_SH.read_text(encoding="utf-8"))
        _write_executable(
            self.tree / "scripts" / "infrastructure" / "teardown-kb.sh", _helper_stub("kb")
        )
        _write_executable(
            self.tree / "scripts" / "infrastructure" / "teardown-prompts.sh",
            _helper_stub("prompts"),
        )

        self.state_file = self.tree / "backend" / ".bedrock_agentcore.yaml"
        self.aws_log = self.root / "aws.log"
        self.aws_log.write_text("", encoding="utf-8")
        self.helper_log = self.root / "helpers.log"
        self.helper_log.write_text("", encoding="utf-8")

    def write_state(self, region: str | None) -> None:
        """Write a deployment state file; ``None`` records no runtime ARN."""
        self.state_file.write_text("agents:\n  gameagentruntime: {}\n", encoding="utf-8")
        self.state_arn = (
            "null" if region is None
            else f"arn:aws:bedrock-agentcore:{region}:{ACCOUNT_ID}:runtime/{RUNTIME_ID}"
        )

    def run_teardown(
        self,
        *,
        region: str | None = None,
        default_region: str | None = None,
        configured_region: str = "us-west-2",
        configure_exit: str = "0",
        existing_stacks: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE"):
            env.pop(name, None)
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env['PATH']}",
                "STUB_AWS_LOG": str(self.aws_log),
                "STUB_HELPER_LOG": str(self.helper_log),
                "STUB_CONFIGURED_REGION": configured_region,
                "STUB_CONFIGURE_EXIT": configure_exit,
                "STUB_EXISTING_STACKS": " ".join(existing_stacks),
                "STUB_STATE_ARN": getattr(self, "state_arn", "null"),
            }
        )
        if region is not None:
            env["AWS_REGION"] = region
        if default_region is not None:
            env["AWS_DEFAULT_REGION"] = default_region
        return subprocess.run(
            ["bash", str(self.script), "--yes"],
            cwd=self.tree,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def aws_calls(self) -> list[str]:
        return self.aws_log.read_text(encoding="utf-8").splitlines()

    def helper_calls(self) -> list[str]:
        return self.helper_log.read_text(encoding="utf-8").splitlines()

    def regions_passed_to_aws(self) -> set[str]:
        regions = set()
        for call in self.aws_calls():
            arguments = call.split()
            for index, argument in enumerate(arguments[:-1]):
                if argument == "--region":
                    regions.add(arguments[index + 1])
        return regions


class TeardownRegionResolutionTests(_TeardownTestCase):
    """AWS_REGION, then AWS_DEFAULT_REGION, then the profile, then us-west-2."""

    def test_exported_region_wins_over_the_configured_profile_region(self) -> None:
        result = self.run_teardown(region="eu-west-1", configured_region="us-west-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: eu-west-1", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"eu-west-1"})
        self.assertNotIn("configure get region", self.aws_calls())

    def test_default_region_is_used_when_aws_region_is_unset(self) -> None:
        result = self.run_teardown(default_region="eu-central-1", configured_region="us-west-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: eu-central-1", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"eu-central-1"})

    def test_exported_region_wins_over_the_default_region(self) -> None:
        result = self.run_teardown(region="eu-west-1", default_region="eu-central-1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: eu-west-1", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"eu-west-1"})

    def test_configured_profile_region_is_used_when_nothing_is_exported(self) -> None:
        result = self.run_teardown(configured_region="ap-southeast-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: ap-southeast-2", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"ap-southeast-2"})

    def test_falls_back_to_us_west_2_when_the_profile_has_no_region(self) -> None:
        for description, configured_region, configure_exit in (
            ("the lookup fails", "", "1"),
            ("the lookup answers nothing", "", "0"),
        ):
            with self.subTest(description):
                self.aws_log.write_text("", encoding="utf-8")
                result = self.run_teardown(
                    configured_region=configured_region, configure_exit=configure_exit
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Region: us-west-2", result.stdout)
                self.assertEqual(self.regions_passed_to_aws(), {"us-west-2"})

    def test_the_resolved_region_reaches_both_teardown_helpers(self) -> None:
        result = self.run_teardown(region="eu-west-1", configured_region="us-west-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.helper_calls(), ["kb=eu-west-1", "prompts=eu-west-1"])


class TeardownStateRegionGuardTests(_TeardownTestCase):
    """A state file from another Region stops the teardown before any deletion."""

    def test_mismatch_deletes_nothing_and_exits_non_zero(self) -> None:
        self.write_state("eu-west-1")
        result = self.run_teardown(configured_region="us-west-2", existing_stacks=ALL_STACKS)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Region mismatch", result.stdout)
        self.assertIn("records a deployment in eu-west-1", result.stdout)
        self.assertIn("resolved us-west-2", result.stdout)
        self.assertIn("AWS_REGION=eu-west-1 bash scripts/teardown.sh", result.stdout)
        self.assertNotIn(SUCCESS, result.stdout)

        # Only the two reads that resolve the account and Region ran: no stack
        # was described, nothing was deleted, and neither helper was called.
        self.assertEqual(
            self.aws_calls(),
            ["configure get region", "sts get-caller-identity --query Account --output text"],
        )
        self.assertEqual(self.helper_calls(), [])
        self.assertTrue(self.state_file.exists(), "the state file must survive a refused teardown")

    def test_matching_region_proceeds(self) -> None:
        self.write_state("eu-west-1")
        result = self.run_teardown(region="eu-west-1", existing_stacks=ALL_STACKS)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Region mismatch", result.stdout)
        self.assertIn(SUCCESS, result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"eu-west-1"})

    def test_state_without_a_runtime_arn_proceeds(self) -> None:
        self.write_state(None)
        result = self.run_teardown(region="eu-west-1", existing_stacks=ALL_STACKS)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Region mismatch", result.stdout)
        self.assertIn(SUCCESS, result.stdout)


class TeardownSummaryTests(_TeardownTestCase):
    """The summary reports what was found, and a partial teardown is not success."""

    def test_reports_success_and_lists_the_stacks_it_deleted(self) -> None:
        result = self.run_teardown(region="us-west-2", existing_stacks=ALL_STACKS)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(SUCCESS, result.stdout)
        for stack in ALL_STACKS:
            self.assertIn(stack, result.stdout)
        self.assertNotIn("Stacks not found:", result.stdout)

    def test_lists_the_stacks_that_were_not_found_alongside_the_deleted_ones(self) -> None:
        result = self.run_teardown(
            region="us-west-2", existing_stacks=("game-agent-infrastructure",)
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(SUCCESS, result.stdout)
        self.assertIn("Stacks deleted: game-agent-infrastructure", result.stdout)
        self.assertIn("Stacks not found: game-agent-security", result.stdout)

    def test_no_stack_found_with_a_deployment_state_is_not_reported_as_success(self) -> None:
        self.write_state("us-west-2")
        result = self.run_teardown(region="us-west-2")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertNotIn("Teardown complete (application-specific resources deleted)", result.stdout)
        self.assertIn("teardown is incomplete", result.stdout)
        self.assertIn("No Game Agent stack was found in us-west-2", result.stdout)
        self.assertIn("Stacks not found: game-agent-security", result.stdout)

    def test_a_clean_account_reports_nothing_to_tear_down_and_exits_zero(self) -> None:
        result = self.run_teardown(region="us-west-2")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn("Nothing to tear down", result.stdout)


class TeardownStaticChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.script_text = TEARDOWN_SH.read_text(encoding="utf-8")

    def test_script_has_valid_bash_syntax(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(TEARDOWN_SH)], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_configured_region_never_overwrites_an_exported_one(self) -> None:
        self.assertNotIn("AWS_REGION=$(aws configure get region", self.script_text)
        self.assertIn(
            'AWS_REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-'
            '$(aws configure get region 2>/dev/null || true)}}"',
            self.script_text,
        )

    def test_both_teardown_helpers_receive_the_resolved_region(self) -> None:
        for helper in ("teardown-kb.sh", "teardown-prompts.sh"):
            with self.subTest(helper=helper):
                self.assertIn(
                    f'AWS_REGION="$AWS_REGION" bash scripts/infrastructure/{helper}',
                    self.script_text,
                )


if __name__ == "__main__":
    unittest.main()
