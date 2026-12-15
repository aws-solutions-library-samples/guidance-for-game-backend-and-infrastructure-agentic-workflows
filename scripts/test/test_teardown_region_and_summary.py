"""Behavior tests for scripts/teardown.sh's Region, lookups and summary (#854).

``AWS_REGION=$(aws configure get region || echo "us-west-2")`` overwrote an
exported Region with the profile's configured one, so a deployment made with
``AWS_REGION=<region>`` was torn down somewhere else: every stack reported as
not found, while Step 4 still deleted the AgentCore resources named in
``backend/.bedrock_agentcore.yaml`` and the script exited 0 with "teardown
completed successfully". What is checked here:

- The Region resolves with the same expression ``scripts/deploy.sh`` uses, so a
  teardown targets the Region a deploy with the same environment went to. Both
  selectors are run over one matrix of environments and must agree.
- A deployment state file that cannot be read, or whose runtime ARN names
  another Region, stops the teardown before the first deletion.
- A stack counts as missing only on CloudFormation's explicit
  stack-does-not-exist answer. A lookup that fails for any other reason leaves
  the stack in place and makes the run incomplete.
- A failed ``agentcore destroy`` whose verification also fails keeps the state
  file and carries the failure into the exit status.
- An AgentCore Memory or orphaned runtime/Memory counts as gone only when its
  deletion succeeds or answers ResourceNotFound; any other failure makes the
  run incomplete, as does an orphan listing that fails, and a failed Memory
  deletion keeps the state file (#868).
- After a failed Knowledge Base stack wait, only the stack-does-not-exist answer
  records the stack as deleted (#869).
- The Knowledge Base helper clears both the ``GBAW_``-prefixed IDs the deploy
  writes and the unprefixed ones from ``backend/.env.local``, for the stacks it
  saw gone and no others, and says it cleaned the file only when a line went
  (#876).
- The closing summary reports the stacks found and deleted, including the ones
  the Knowledge Base helper handled, and a run that confirmed nothing does not
  report success.

The scripts run in a throwaway tree against offline ``aws``, ``yq``, ``jq`` and
``uv`` stubs ahead of PATH, so nothing here uses credentials or AWS resources.
All identifiers are synthetic.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEARDOWN_SH = PROJECT_ROOT / "scripts" / "teardown.sh"
DEPLOY_SH = PROJECT_ROOT / "scripts" / "deploy.sh"
TEARDOWN_KB_SH = PROJECT_ROOT / "scripts" / "infrastructure" / "teardown-kb.sh"
DEPLOY_KB_SH = PROJECT_ROOT / "scripts" / "infrastructure" / "deploy-kb.sh"

ACCOUNT_ID = "123456789012"
RUNTIME_ID = "gameagentruntime-AbCdEf1234"
MEMORY_ID = "gameagentruntime_mem-AbCdEf1234"
ALL_STACKS = (
    "game-agent-security",
    "game-agent-observability",
    "game-agent-frontend",
    "game-agent-guardrails",
    "game-agent-infrastructure",
    "game-agent-solution-tracking",
)
SUCCESS = "teardown completed successfully"

# Offline aws stub. It records every call, answers the reads the scripts make,
# and reproduces the three answers the lookups have to tell apart: a stack that
# exists, CloudFormation's explicit stack-does-not-exist ValidationError, and a
# lookup that failed for another reason (AccessDenied). The STUB_* knobs also
# fail a stack wait and pick the re-check's answer, list orphaned AgentCore
# resources, and choose what an AgentCore deletion answers.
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
        if [ -n "$stack" ] && [ -f "$STUB_STATE_DIR/waited-$stack" ]; then
            case "${{STUB_RECHECK:-gone}}" in
                exists) printf '%s\\n' DELETE_FAILED; exit 0 ;;
                throttled)
                    printf '%s\\n' "An error occurred (Throttling) when calling the DescribeStacks operation (reached max retries: 2): Rate exceeded" >&2
                    exit 254
                    ;;
                *)
                    printf '%s\\n' "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id $stack does not exist" >&2
                    exit 254
                    ;;
            esac
        fi
        case " $STUB_DENIED_STACKS " in
            *" $stack "*)
                printf '%s\\n' "An error occurred (AccessDeniedException) when calling the DescribeStacks operation: User: arn:aws:iam::{ACCOUNT_ID}:role/teardown is not authorized to perform: cloudformation:DescribeStacks" >&2
                exit 254
                ;;
        esac
        case " $STUB_EXISTING_STACKS " in
            *" $stack "*)
                # The stub's stacks carry no outputs, so an Outputs query answers
                # nothing rather than a bucket name.
                case "$*" in
                    *DocumentBucketName*) ;;
                    *) printf '%s\\n' CREATE_COMPLETE ;;
                esac
                ;;
            *)
                printf '%s\\n' "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id $stack does not exist" >&2
                exit 254
                ;;
        esac
        ;;
    "s3api head-bucket")
        exit 254
        ;;
    "cloudformation wait")
        case " $STUB_WAIT_FAIL_STACKS " in
            *" $stack "*)
                : > "$STUB_STATE_DIR/waited-$stack"
                printf '%s\\n' "Waiter StackDeleteComplete failed: Max attempts exceeded" >&2
                exit 255
                ;;
        esac
        ;;
    "bedrock-agentcore-control list-agent-runtimes"|"bedrock-agentcore-control list-memories")
        if [ "${{STUB_LIST_EXIT:-0}}" != "0" ]; then
            case "$2" in
                list-memories) operation=ListMemories ;;
                *) operation=ListAgentRuntimes ;;
            esac
            printf '%s\\n' "An error occurred (AccessDeniedException) when calling the $operation operation: User: arn:aws:iam::{ACCOUNT_ID}:role/teardown is not authorized to perform: bedrock-agentcore:$operation" >&2
            exit "$STUB_LIST_EXIT"
        fi
        case "$2" in
            list-memories) printf '%s\\n' "$STUB_ORPHAN_MEMORIES" ;;
            *) printf '%s\\n' "$STUB_ORPHAN_RUNTIMES" ;;
        esac
        ;;
    "bedrock-agentcore-control delete-memory"|"bedrock-agentcore-control delete-agent-runtime")
        case "$2" in
            delete-memory) answer="${{STUB_DELETE_MEMORY:-ok}}" operation=DeleteMemory ;;
            *) answer="${{STUB_DELETE_RUNTIME:-ok}}" operation=DeleteAgentRuntime ;;
        esac
        case "$answer" in
            denied)
                printf '%s\\n' "An error occurred (AccessDeniedException) when calling the $operation operation: User: arn:aws:iam::{ACCOUNT_ID}:role/teardown is not authorized to perform: bedrock-agentcore:$operation" >&2
                exit 254
                ;;
            not_found)
                printf '%s\\n' "An error occurred (ResourceNotFoundException) when calling the $operation operation: Resource not found" >&2
                exit 254
                ;;
        esac
        printf '%s\\n' '{{"status": "DELETING"}}'
        ;;
    "bedrock-agentcore-control get-agent-runtime")
        case "${{STUB_RUNTIME_LOOKUP:-not_found}}" in
            denied)
                printf '%s\\n' "An error occurred (AccessDeniedException) when calling the GetAgentRuntime operation: User: arn:aws:iam::{ACCOUNT_ID}:role/teardown is not authorized to perform: bedrock-agentcore:GetAgentRuntime" >&2
                exit 254
                ;;
            *)
                printf '%s\\n' "An error occurred (ResourceNotFoundException) when calling the GetAgentRuntime operation: Agent runtime not found" >&2
                exit 254
                ;;
        esac
        ;;
esac
exit 0
"""

# yq eval '<expression>' <file>: $2 is the expression and $3 the file.
YQ_STUB = """#!/bin/bash
if [ "${STUB_YQ_EXIT:-0}" != "0" ]; then
    printf '%s\\n' "Error: bad file $3: yaml: line 2: could not find expected ':'" >&2
    exit "$STUB_YQ_EXIT"
fi
case "$2" in
    *agent_arn*) printf '%s\\n' "${STUB_STATE_ARN:-null}" ;;
    *memory_id*) printf '%s\\n' "${STUB_STATE_MEMORY_ID:-null}" ;;
    *) printf '%s\\n' null ;;
esac
"""

UV_STUB = """#!/bin/bash
exit "${STUB_UV_EXIT:-0}"
"""

# jq is only reached through the CloudTrail bucket path, which needs a bucket the
# aws stub never reports; the stub exists so the prerequisite check passes
# instead of trying to install jq.
TRUE_STUB = "#!/bin/bash\nexit 0\n"


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _write_stub_bin(directory: Path) -> Path:
    """Write the offline CLI stubs into ``directory`` and return it."""
    directory.mkdir(parents=True, exist_ok=True)
    _write_executable(directory / "aws", AWS_STUB)
    _write_executable(directory / "yq", YQ_STUB)
    _write_executable(directory / "jq", TRUE_STUB)
    _write_executable(directory / "uv", UV_STUB)
    return directory


def _helper_stub(name: str) -> str:
    return (
        "#!/bin/bash\n"
        f'printf \'{name}=%s\\n\' "${{AWS_REGION:-<unset>}}" >> "$STUB_HELPER_LOG"\n'
    )


def _region_selector(script: Path) -> list[str]:
    """The lines of a script that resolve AWS_REGION, in order."""
    return [
        line
        for line in script.read_text(encoding="utf-8").splitlines()
        if line.startswith('AWS_REGION="${AWS_REGION')
    ]


class _TeardownTestCase(unittest.TestCase):
    """Runs the real teardown.sh in a throwaway tree with offline stubs."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gbaw-teardown-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

        self.bin_dir = _write_stub_bin(self.root / "bin")

        self.tree = self.root / "repo"
        (self.tree / "scripts" / "infrastructure").mkdir(parents=True)
        (self.tree / "backend").mkdir()
        self.script = self.tree / "scripts" / "teardown.sh"
        _write_executable(self.script, TEARDOWN_SH.read_text(encoding="utf-8"))
        self.kb_helper = self.tree / "scripts" / "infrastructure" / "teardown-kb.sh"
        _write_executable(self.kb_helper, _helper_stub("kb"))
        _write_executable(
            self.tree / "scripts" / "infrastructure" / "teardown-prompts.sh",
            _helper_stub("prompts"),
        )

        self.state_file = self.tree / "backend" / ".bedrock_agentcore.yaml"
        self.aws_log = self.root / "aws.log"
        self.aws_log.write_text("", encoding="utf-8")
        self.helper_log = self.root / "helpers.log"
        self.helper_log.write_text("", encoding="utf-8")
        self.stub_state = self.root / "stub-state"
        self.stub_state.mkdir()

    def install_real_kb_helper(self) -> None:
        """Swap the logging stub for the Knowledge Base helper the parent ships."""
        _write_executable(self.kb_helper, TEARDOWN_KB_SH.read_text(encoding="utf-8"))

    def write_state(self, region: str | None, memory_id: str | None = None) -> None:
        """Write a deployment state file; ``None`` records no runtime ARN or Memory."""
        self.state_file.write_text("agents:\n  gameagentruntime: {}\n", encoding="utf-8")
        self.state_memory_id = memory_id or "null"
        self.state_arn = (
            "null" if region is None
            else f"arn:aws:bedrock-agentcore:{region}:{ACCOUNT_ID}:runtime/{RUNTIME_ID}"
        )

    def write_malformed_state(self) -> None:
        """Write a state file yq cannot parse, and make the stub report that."""
        self.state_file.write_text("agents:\n  gameagentruntime: : :\n", encoding="utf-8")
        self.yq_exit = "1"

    def run_teardown(
        self,
        *,
        region: str | None = None,
        default_region: str | None = None,
        configured_region: str = "us-west-2",
        configure_exit: str = "0",
        existing_stacks: tuple[str, ...] = (),
        denied_stacks: tuple[str, ...] = (),
        runtime_lookup: str = "not_found",
        uv_exit: str = "0",
        delete_memory: str = "ok",
        delete_runtime: str = "ok",
        orphan_runtimes: tuple[str, ...] = (),
        orphan_memories: tuple[str, ...] = (),
        list_exit: str = "0",
        wait_fail_stacks: tuple[str, ...] = (),
        recheck: str = "gone",
        kb_helper_only: bool = False,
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
                "STUB_DENIED_STACKS": " ".join(denied_stacks),
                "STUB_RUNTIME_LOOKUP": runtime_lookup,
                "STUB_UV_EXIT": uv_exit,
                "STUB_YQ_EXIT": getattr(self, "yq_exit", "0"),
                "STUB_STATE_ARN": getattr(self, "state_arn", "null"),
                "STUB_STATE_MEMORY_ID": getattr(self, "state_memory_id", "null"),
                "STUB_STATE_DIR": str(self.stub_state),
                "STUB_DELETE_MEMORY": delete_memory,
                "STUB_DELETE_RUNTIME": delete_runtime,
                # The CLI's text output separates the IDs with tabs.
                "STUB_ORPHAN_RUNTIMES": "\t".join(orphan_runtimes),
                "STUB_ORPHAN_MEMORIES": "\t".join(orphan_memories),
                "STUB_LIST_EXIT": list_exit,
                "STUB_WAIT_FAIL_STACKS": " ".join(wait_fail_stacks),
                "STUB_RECHECK": recheck,
            }
        )
        if region is not None:
            env["AWS_REGION"] = region
        if default_region is not None:
            env["AWS_DEFAULT_REGION"] = default_region
        # kb_helper_only runs the Knowledge Base helper on its own, as an operator
        # can, with no parent outcome file.
        command = ["bash", str(self.kb_helper if kb_helper_only else self.script), "--yes"]
        return subprocess.run(
            command,
            cwd=self.tree,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def aws_calls(self) -> list[str]:
        return self.aws_log.read_text(encoding="utf-8").splitlines()

    def aws_log_text(self) -> str:
        return self.aws_log.read_text(encoding="utf-8")

    def delete_calls(self) -> list[str]:
        return [call for call in self.aws_calls() if "delete" in call]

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
    """An exported AWS_REGION, otherwise us-west-2: deploy.sh's own selection."""

    def test_exported_region_wins_over_the_configured_profile_region(self) -> None:
        result = self.run_teardown(region="eu-west-1", configured_region="us-west-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: eu-west-1", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"eu-west-1"})

    def test_exported_region_wins_over_the_default_region(self) -> None:
        result = self.run_teardown(region="eu-west-1", default_region="eu-central-1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: eu-west-1", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"eu-west-1"})

    def test_the_default_region_is_ignored_because_deploy_ignores_it(self) -> None:
        result = self.run_teardown(default_region="eu-central-1", configured_region="us-west-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: us-west-2", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"us-west-2"})

    def test_the_configured_profile_region_is_never_read(self) -> None:
        result = self.run_teardown(configured_region="ap-southeast-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: us-west-2", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"us-west-2"})
        self.assertNotIn("configure get region", self.aws_calls())

    def test_falls_back_to_us_west_2_when_nothing_is_exported(self) -> None:
        result = self.run_teardown(configured_region="", configure_exit="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: us-west-2", result.stdout)
        self.assertEqual(self.regions_passed_to_aws(), {"us-west-2"})

    def test_the_resolved_region_reaches_both_teardown_helpers(self) -> None:
        result = self.run_teardown(region="eu-west-1", configured_region="us-west-2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.helper_calls(), ["kb=eu-west-1", "prompts=eu-west-1"])


class DeployAndTeardownRegionAgreementTests(unittest.TestCase):
    """deploy.sh and teardown.sh must pick the same Region, or teardown misses.

    A teardown that resolves a Region the deploy with the same environment never
    used deletes nothing it should and reports nothing useful, which is what
    #854 reported. These run both scripts' own selector lines over one matrix of
    environments, under ``set -e`` as the scripts do, and fail on any drift.
    Aligning both on AWS_REGION, AWS_DEFAULT_REGION, the profile's Region, then
    us-west-2 is proposed in #862.
    """

    ENVIRONMENTS = (
        ("nothing set", {}),
        ("AWS_REGION set", {"AWS_REGION": "eu-west-1"}),
        ("AWS_DEFAULT_REGION set", {"AWS_DEFAULT_REGION": "eu-central-1"}),
        (
            "both exported",
            {"AWS_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "eu-central-1"},
        ),
        ("a profile Region", {"STUB_CONFIGURED_REGION": "ap-southeast-2"}),
        (
            "a profile Region and AWS_DEFAULT_REGION",
            {
                "STUB_CONFIGURED_REGION": "ap-southeast-2",
                "AWS_DEFAULT_REGION": "eu-central-1",
            },
        ),
        (
            "a profile Region and AWS_REGION",
            {"STUB_CONFIGURED_REGION": "ap-southeast-2", "AWS_REGION": "eu-west-1"},
        ),
    )

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gbaw-region-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.bin_dir = _write_stub_bin(self.root / "bin")
        self.aws_log = self.root / "aws.log"
        self.aws_log.write_text("", encoding="utf-8")

    def resolve(self, script: Path, overrides: dict[str, str]) -> str:
        selector = _region_selector(script)
        self.assertTrue(
            selector, f"no AWS_REGION selector found in {script.name}; the test needs updating"
        )
        program = "\n".join(selector) + '\nprintf "%s\\n" "$AWS_REGION"\n'

        env = os.environ.copy()
        for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE"):
            env.pop(name, None)
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env['PATH']}",
                "STUB_AWS_LOG": str(self.aws_log),
                "STUB_CONFIGURED_REGION": "",
                "STUB_CONFIGURE_EXIT": "1",
            }
        )
        env.update(overrides)

        # -e reproduces the scripts' own `set -e`: a selector that ends the run
        # when the profile has no Region configured must fail here too.
        result = subprocess.run(
            ["bash", "-e", "-c", program],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"{script.name}: {result.stderr}")
        return result.stdout.strip()

    def test_both_scripts_use_the_same_selector(self) -> None:
        self.assertEqual(_region_selector(DEPLOY_SH), _region_selector(TEARDOWN_SH))

    def test_the_old_profile_lookup_is_gone_from_teardown(self) -> None:
        self.assertNotIn(
            "AWS_REGION=$(aws configure get region",
            TEARDOWN_SH.read_text(encoding="utf-8"),
        )

    def test_the_selectors_agree_on_every_environment(self) -> None:
        for description, overrides in self.ENVIRONMENTS:
            with self.subTest(description):
                self.assertEqual(
                    self.resolve(DEPLOY_SH, overrides),
                    self.resolve(TEARDOWN_SH, overrides),
                )

    def test_an_exported_region_is_honored_and_the_default_is_us_west_2(self) -> None:
        for description, overrides in self.ENVIRONMENTS:
            expected = overrides.get("AWS_REGION", "us-west-2")
            with self.subTest(description):
                self.assertEqual(self.resolve(TEARDOWN_SH, overrides), expected)


class TeardownStateFileGuardTests(_TeardownTestCase):
    """A state file that is unreadable, or from another Region, stops the run."""

    def test_an_unreadable_state_file_stops_before_any_deletion(self) -> None:
        self.write_malformed_state()
        result = self.run_teardown(region="us-west-2", existing_stacks=ALL_STACKS)

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Could not read backend/.bedrock_agentcore.yaml", result.stdout)
        self.assertIn("nothing was deleted", result.stdout)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertEqual(self.delete_calls(), [])
        self.assertEqual(self.helper_calls(), [])
        self.assertTrue(self.state_file.exists(), "the state file must survive a refused run")

    def test_mismatch_deletes_nothing_and_exits_non_zero(self) -> None:
        self.write_state("eu-west-1")
        result = self.run_teardown(existing_stacks=ALL_STACKS)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Region mismatch", result.stdout)
        self.assertIn("records a deployment in eu-west-1", result.stdout)
        self.assertIn("resolved us-west-2", result.stdout)
        self.assertIn("AWS_REGION=eu-west-1 bash scripts/teardown.sh", result.stdout)
        self.assertNotIn(SUCCESS, result.stdout)

        # Only the account read ran: no stack was described, nothing was deleted,
        # and neither helper was called.
        self.assertEqual(
            self.aws_calls(),
            ["sts get-caller-identity --query Account --output text"],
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


class TeardownStackLookupTests(_TeardownTestCase):
    """A failed lookup is not proof a stack is gone."""

    def test_a_failed_lookup_is_not_reported_as_a_missing_stack(self) -> None:
        # One stack answers, the other five fail with AccessDenied.
        denied = tuple(stack for stack in ALL_STACKS if stack != "game-agent-solution-tracking")
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=("game-agent-solution-tracking",),
            denied_stacks=denied,
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn("teardown is incomplete", result.stdout)
        self.assertIn("Stacks that could not be checked:", result.stdout)
        for stack in denied:
            self.assertIn(stack, result.stdout.split("Stacks that could not be checked:")[1])
            self.assertNotIn(f"delete-stack --stack-name {stack}", self.aws_log_text())
        self.assertIn("Stacks deleted: game-agent-solution-tracking", result.stdout)

    def test_an_explicit_does_not_exist_is_still_reported_as_missing(self) -> None:
        result = self.run_teardown(region="us-west-2")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Nothing to tear down", result.stdout)
        self.assertNotIn("could not be checked", result.stdout)


class TeardownAgentCoreVerificationTests(_TeardownTestCase):
    """A deletion that could not be verified is not a deletion."""

    def test_a_failed_destroy_with_an_unverifiable_runtime_keeps_the_state_file(self) -> None:
        self.write_state("us-west-2")
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            uv_exit="1",
            runtime_lookup="denied",
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn(f"Could not verify that AgentCore Runtime {RUNTIME_ID} was deleted", result.stdout)
        self.assertIn("the deletion could not be confirmed", result.stdout)
        self.assertIn("Keeping .bedrock_agentcore.yaml", result.stdout)
        self.assertTrue(
            self.state_file.exists(),
            "an unverified AgentCore deletion must leave the retry state in place",
        )

    def test_a_failed_destroy_with_a_confirmed_not_found_completes(self) -> None:
        self.write_state("us-west-2")
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            uv_exit="1",
            runtime_lookup="not_found",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("AgentCore Runtime deleted", result.stdout)
        self.assertIn(SUCCESS, result.stdout)
        self.assertFalse(self.state_file.exists())

    def test_a_successful_destroy_does_not_need_the_verification_to_answer(self) -> None:
        self.write_state("us-west-2")
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            uv_exit="0",
            runtime_lookup="denied",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("AgentCore Runtime deleted", result.stdout)
        self.assertIn(SUCCESS, result.stdout)
        self.assertFalse(self.state_file.exists())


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


class TeardownHelperOutcomeTests(_TeardownTestCase):
    """What the Knowledge Base helper did reaches the parent's summary.

    The helper deletes its own stacks in a separate process, so a run whose only
    resource was a Knowledge Base used to end in "Nothing to tear down" after the
    helper had deleted a stack and waited for it.
    """

    def test_a_knowledge_base_stack_the_helper_deleted_is_listed_as_deleted(self) -> None:
        self.install_real_kb_helper()
        result = self.run_teardown(region="us-west-2", existing_stacks=("game-agent-kb-cost",))

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Stacks deleted: game-agent-kb-cost", result.stdout)
        self.assertIn(SUCCESS, result.stdout)
        self.assertNotIn("Nothing to tear down", result.stdout)
        self.assertIn(
            "cloudformation delete-stack --stack-name game-agent-kb-cost --region us-west-2",
            self.aws_calls(),
        )

    def test_knowledge_base_stacks_that_are_absent_are_listed_as_not_found(self) -> None:
        self.install_real_kb_helper()
        result = self.run_teardown(
            region="us-west-2", existing_stacks=("game-agent-kb-cost", *ALL_STACKS)
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Stacks not found:", result.stdout)
        not_found = result.stdout.split("Stacks not found:")[1]
        self.assertIn("game-agent-kb-gamelift", not_found)
        self.assertIn("game-agent-kb-eks", not_found)

    def test_a_knowledge_base_lookup_failure_makes_the_run_incomplete(self) -> None:
        self.install_real_kb_helper()
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=("game-agent-kb-cost",),
            denied_stacks=("game-agent-kb-eks",),
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn("Stacks that could not be checked: game-agent-kb-eks", result.stdout)
        self.assertNotIn("delete-stack --stack-name game-agent-kb-eks", self.aws_log_text())


class TeardownMemoryOutcomeTests(_TeardownTestCase):
    """A Memory counts as deleted only when the deletion or ResourceNotFound says so (#868)."""

    def test_a_denied_memory_deletion_keeps_the_state_file_and_fails_the_run(self) -> None:
        self.write_state("us-west-2", memory_id=MEMORY_ID)
        result = self.run_teardown(
            region="us-west-2", existing_stacks=ALL_STACKS, delete_memory="denied"
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertNotIn("already deleted", result.stdout)
        self.assertIn(f"Could not delete AgentCore Memory {MEMORY_ID}", result.stdout)
        self.assertIn("AccessDeniedException", result.stdout)
        self.assertIn("AgentCore resources that could not be deleted:", result.stdout)
        self.assertIn(f"- AgentCore Memory {MEMORY_ID}", result.stdout)
        self.assertIn("was kept so the teardown can be retried", result.stdout)
        self.assertNotIn("AgentCore Runtime: the deletion could not be confirmed", result.stdout)
        self.assertTrue(self.state_file.exists(), "the Memory a retry needs must stay recorded")

    def test_a_memory_that_is_already_gone_completes(self) -> None:
        self.write_state("us-west-2", memory_id=MEMORY_ID)
        result = self.run_teardown(
            region="us-west-2", existing_stacks=ALL_STACKS, delete_memory="not_found"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"AgentCore Memory {MEMORY_ID} was already deleted", result.stdout)
        self.assertIn(SUCCESS, result.stdout)
        self.assertFalse(self.state_file.exists())

    def test_a_memory_deletion_that_succeeds_completes(self) -> None:
        self.write_state("us-west-2", memory_id=MEMORY_ID)
        result = self.run_teardown(region="us-west-2", existing_stacks=ALL_STACKS)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"AgentCore Memory {MEMORY_ID} deleted", result.stdout)
        self.assertIn(SUCCESS, result.stdout)
        self.assertFalse(self.state_file.exists())
        self.assertIn(
            f"bedrock-agentcore-control delete-memory --memory-id {MEMORY_ID} --region us-west-2",
            self.aws_calls(),
        )

    def test_the_orphan_sweep_does_not_report_the_failed_memory_twice(self) -> None:
        self.write_state("us-west-2", memory_id=MEMORY_ID)
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            delete_memory="denied",
            orphan_memories=(MEMORY_ID,),
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(f"orphaned AgentCore Memory {MEMORY_ID}", result.stdout)
        self.assertEqual(
            sum(1 for call in self.aws_calls() if call.startswith("bedrock-agentcore-control delete-memory")),
            1,
        )


class TeardownOrphanSweepTests(_TeardownTestCase):
    """A failed orphan deletion is not a completed teardown (#868)."""

    def test_a_failed_orphan_runtime_deletion_makes_the_run_incomplete(self) -> None:
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            orphan_runtimes=("gameagentruntime-Orphan0001",),
            delete_runtime="denied",
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn("- orphaned AgentCore Runtime gameagentruntime-Orphan0001", result.stdout)

    def test_a_failed_orphan_memory_deletion_makes_the_run_incomplete(self) -> None:
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            orphan_memories=("gameagent_mem-Orphan0001", "gameagent_mem-Orphan0002"),
            delete_memory="denied",
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn("- orphaned AgentCore Memory gameagent_mem-Orphan0001", result.stdout)
        self.assertIn("- orphaned AgentCore Memory gameagent_mem-Orphan0002", result.stdout)

    def test_orphans_that_delete_or_are_already_gone_complete(self) -> None:
        for answer in ("ok", "not_found"):
            with self.subTest(answer=answer):
                result = self.run_teardown(
                    region="us-west-2",
                    existing_stacks=ALL_STACKS,
                    orphan_runtimes=("gameagentruntime-Orphan0001",),
                    orphan_memories=("gameagent_mem-Orphan0001",),
                    delete_runtime=answer,
                    delete_memory=answer,
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(SUCCESS, result.stdout)

    def test_a_failed_listing_makes_the_run_incomplete(self) -> None:
        result = self.run_teardown(region="us-west-2", existing_stacks=ALL_STACKS, list_exit="254")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn("orphaned runtimes were not checked", result.stdout)
        self.assertIn("orphaned memories were not checked", result.stdout)
        self.assertIn("Orphaned AgentCore runtimes could not be listed", result.stdout)
        self.assertIn("Orphaned AgentCore memories could not be listed", result.stdout)
        self.assertNotIn("No orphaned memories found", result.stdout)
        # Each failed listing names its cause, as the other failure paths do.
        self.assertIn("when calling the ListAgentRuntimes operation", result.stdout)
        self.assertIn("when calling the ListMemories operation", result.stdout)

    def test_the_orphan_queries_skip_resources_already_deleting(self) -> None:
        self.run_teardown(region="us-west-2", existing_stacks=ALL_STACKS)
        listings = [call for call in self.aws_calls() if call.startswith("bedrock-agentcore-control list-")]
        self.assertEqual(len(listings), 2, self.aws_calls())
        for call in listings:
            self.assertIn("status != `DELETING`", call)


class TeardownKnowledgeBaseRecheckTests(_TeardownTestCase):
    """After a failed wait, only stack-does-not-exist proves a KB stack is gone (#869)."""

    STACK = "game-agent-kb-cost"

    def run_failed_wait(self, recheck: str) -> subprocess.CompletedProcess[str]:
        self.install_real_kb_helper()
        return self.run_teardown(
            region="us-west-2",
            existing_stacks=(self.STACK,),
            wait_fail_stacks=(self.STACK,),
            recheck=recheck,
        )

    def test_a_throttled_recheck_is_not_recorded_as_deleted(self) -> None:
        result = self.run_failed_wait("throttled")

        # The parent carries on past the helper's non-zero exit: later steps
        # still run and the summary names the helper's status.
        self.assertIn("Knowledge Base helper: exited with status 1", result.stdout)
        self.assertIn("Step 6: Cleaning up downloaded documentation", result.stdout)

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertNotIn("KB torn down (verified)", result.stdout)
        self.assertIn(f"Could not verify that {self.STACK} was deleted", result.stdout)
        self.assertIn(f"Stacks that could not be checked: {self.STACK}", result.stdout)
        self.assertNotIn("Stacks deleted:", result.stdout)

    def test_a_stack_that_still_exists_is_not_recorded_as_deleted(self) -> None:
        result = self.run_failed_wait("exists")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("stack deletion failed - stack still exists", result.stdout)
        self.assertIn(f"Stacks that could not be checked: {self.STACK}", result.stdout)

    def test_a_standalone_helper_run_with_an_unconfirmed_stack_is_incomplete(self) -> None:
        self.install_real_kb_helper()
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=(self.STACK,),
            wait_fail_stacks=(self.STACK,),
            recheck="throttled",
            kb_helper_only=True,
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Knowledge Base teardown is incomplete!", result.stdout)
        self.assertIn(f"Stacks not confirmed deleted: {self.STACK}", result.stdout)
        self.assertNotIn("All Knowledge Bases torn down!", result.stdout)

    def test_a_standalone_helper_run_that_confirms_every_stack_succeeds(self) -> None:
        self.install_real_kb_helper()
        result = self.run_teardown(
            region="us-west-2", existing_stacks=(self.STACK,), kb_helper_only=True
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("All Knowledge Bases torn down!", result.stdout)

    def test_a_recheck_that_answers_does_not_exist_records_the_deletion(self) -> None:
        result = self.run_failed_wait("gone")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cost KB torn down (verified)", result.stdout)
        self.assertIn(f"Stacks deleted: {self.STACK}", result.stdout)
        self.assertIn(SUCCESS, result.stdout)


class TeardownKnowledgeBaseEnvFileTests(_TeardownTestCase):
    """backend/.env.local keeps only the IDs a retry still needs (#876).

    ``deploy-kb.sh`` writes the ``GBAW_``-prefixed names and the backend reads
    those, so a teardown that removed only the unprefixed ones left the backend
    configured with deleted Knowledge Bases while reporting a cleanup.
    """

    GAMELIFT_ID = "gameliftkb01"
    EKS_ID = "ekskb01"
    COST_ID = "costkb01"
    LEGACY_ID = "legacykb01"
    # Lines no Knowledge Base owns: another helper's entry, a setting, and a name
    # that merely ends with one of the Knowledge Base names.
    UNRELATED = (
        "AWS_REGION=us-west-2",
        "GBAW_ORCHESTRATOR_PROMPT_ARN=arn:aws:bedrock:us-west-2:123456789012:prompt/ABCDEF1234",
        "GBAW_LEGACY_GAMELIFT_KB_ID=notthisone01",
    )

    def setUp(self) -> None:
        super().setUp()
        self.env_file = self.tree / "backend" / ".env.local"

    def write_env_file(self, *lines: str) -> None:
        self.env_file.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

    def env_lines(self) -> list[str]:
        return self.env_file.read_text(encoding="utf-8").splitlines()

    def run_kb_helper(self, **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.install_real_kb_helper()
        return self.run_teardown(region="us-west-2", kb_helper_only=True, **kwargs)  # type: ignore[arg-type]

    def test_the_prefixed_ids_the_deploy_wrote_are_removed(self) -> None:
        self.write_env_file(
            f"GBAW_GAMELIFT_KB_ID={self.GAMELIFT_ID}",
            f"GBAW_EKS_KB_ID={self.EKS_ID}",
            f"GBAW_COST_KB_ID={self.COST_ID}",
            f"GBAW_KNOWLEDGE_BASE_ID={self.LEGACY_ID}",
            *self.UNRELATED,
        )
        result = self.run_kb_helper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_lines(), list(self.UNRELATED))
        self.assertIn("Cleaned up", result.stdout)
        # The IDs are removed, never echoed.
        for value in (self.GAMELIFT_ID, self.EKS_ID, self.COST_ID, self.LEGACY_ID):
            self.assertNotIn(value, result.stdout)

    def test_the_unprefixed_ids_are_removed_as_well(self) -> None:
        self.write_env_file(
            f"GAMELIFT_KB_ID={self.GAMELIFT_ID}",
            f"EKS_KB_ID={self.EKS_ID}",
            f"COST_KB_ID={self.COST_ID}",
            f"KNOWLEDGE_BASE_ID={self.LEGACY_ID}",
            *self.UNRELATED,
        )
        result = self.run_kb_helper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_lines(), list(self.UNRELATED))

    def test_a_stack_whose_outcome_is_unknown_keeps_its_id(self) -> None:
        # The EKS lookup is denied, so this run cannot say that stack is gone:
        # its ID stays for the retry, and so does the legacy name, which belongs
        # to no single stack.
        self.write_env_file(
            f"GBAW_GAMELIFT_KB_ID={self.GAMELIFT_ID}",
            f"GBAW_EKS_KB_ID={self.EKS_ID}",
            f"EKS_KB_ID={self.EKS_ID}",
            f"GBAW_COST_KB_ID={self.COST_ID}",
            f"KNOWLEDGE_BASE_ID={self.LEGACY_ID}",
            *self.UNRELATED,
        )
        result = self.run_kb_helper(denied_stacks=("game-agent-kb-eks",))

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Stacks not confirmed deleted: game-agent-kb-eks", result.stdout)
        self.assertEqual(
            self.env_lines(),
            [
                f"GBAW_EKS_KB_ID={self.EKS_ID}",
                f"EKS_KB_ID={self.EKS_ID}",
                f"KNOWLEDGE_BASE_ID={self.LEGACY_ID}",
                *self.UNRELATED,
            ],
        )

    def test_a_run_that_confirmed_nothing_leaves_the_file_alone(self) -> None:
        lines = (
            f"GBAW_GAMELIFT_KB_ID={self.GAMELIFT_ID}",
            f"GBAW_EKS_KB_ID={self.EKS_ID}",
            f"GBAW_COST_KB_ID={self.COST_ID}",
            *self.UNRELATED,
        )
        self.write_env_file(*lines)
        result = self.run_kb_helper(
            denied_stacks=("game-agent-kb-gamelift", "game-agent-kb-eks", "game-agent-kb-cost")
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.env_lines(), list(lines))
        self.assertNotIn("Cleaned up", result.stdout)

    def test_a_file_with_no_knowledge_base_id_is_not_reported_as_cleaned(self) -> None:
        self.write_env_file(*self.UNRELATED)
        result = self.run_kb_helper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_lines(), list(self.UNRELATED))
        self.assertNotIn("Cleaned up", result.stdout)

    def test_the_removed_names_are_the_ones_the_deploy_writes(self) -> None:
        # Whatever deploy-kb.sh removes before writing is what a teardown has to
        # remove after deleting, so the two lists cannot drift apart.
        deploy_text = DEPLOY_KB_SH.read_text(encoding="utf-8")
        written = set(re.findall(r'^echo "(\w+)=\$', deploy_text, re.MULTILINE))
        self.assertEqual(written, {"GBAW_GAMELIFT_KB_ID", "GBAW_EKS_KB_ID", "GBAW_COST_KB_ID"})

        self.write_env_file(*(f"{name}=removeme01" for name in sorted(written)))
        result = self.run_kb_helper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_lines(), [])


class TeardownStaticChecks(unittest.TestCase):
    def test_the_changed_scripts_have_valid_bash_syntax(self) -> None:
        for script in (TEARDOWN_SH, TEARDOWN_KB_SH):
            with self.subTest(script.name):
                result = subprocess.run(
                    ["bash", "-n", str(script)], capture_output=True, text=True, check=False
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_both_teardown_helpers_receive_the_resolved_region(self) -> None:
        script_text = TEARDOWN_SH.read_text(encoding="utf-8")
        for helper in ("teardown-kb.sh", "teardown-prompts.sh"):
            with self.subTest(helper=helper):
                self.assertIn(
                    f'AWS_REGION="$AWS_REGION" bash scripts/infrastructure/{helper}',
                    script_text,
                )


if __name__ == "__main__":
    unittest.main()
