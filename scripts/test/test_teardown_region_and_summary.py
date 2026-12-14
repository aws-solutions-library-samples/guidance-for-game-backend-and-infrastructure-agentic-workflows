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
- A Memory deletion that failed is not a Memory that is gone, and neither is an
  orphan the sweep could not delete (#868). Both keep the run incomplete.
- After a failed ``stack-delete-complete`` wait, the Knowledge Base helper
  records a deletion only on CloudFormation's explicit stack-does-not-exist
  answer; a throttled or denied re-check leaves the stack unknown (#869).
- The closing summary reports the stacks found and deleted, including the ones
  the Knowledge Base helper handled, and a run that confirmed nothing does not
  report success.

The scripts run in a throwaway tree against offline ``aws``, ``yq``, ``jq`` and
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
DEPLOY_SH = PROJECT_ROOT / "scripts" / "deploy.sh"
TEARDOWN_KB_SH = PROJECT_ROOT / "scripts" / "infrastructure" / "teardown-kb.sh"

ACCOUNT_ID = "123456789012"
RUNTIME_ID = "gameagentruntime-AbCdEf1234"
MEMORY_ID = "gameagentmemory-AbCdEf1234"
ORPHAN_RUNTIME_ID = "gameagentruntime-Orphan0001"
ORPHAN_MEMORY_ID = "gameagentmemory-Orphan0002"
KB_STACK = "game-agent-kb-cost"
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
# and reproduces the three answers the lookups have to tell apart: a resource
# that exists, an explicit not-found answer (CloudFormation's
# stack-does-not-exist ValidationError, or ResourceNotFoundException), and a
# call that failed for another reason (AccessDenied, Throttling).
AWS_STUB = f"""#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_AWS_LOG"

stack=""
resource_id=""
previous=""
for argument in "$@"; do
    case "$previous" in
        --stack-name) stack="$argument" ;;
        --memory-id|--agent-runtime-id) resource_id="$argument" ;;
    esac
    previous="$argument"
done

# True once this stack's own delete-stack call has been issued, which is what
# separates the lookup before a deletion from the re-check after it.
deletion_requested() {{
    grep -q -- "delete-stack --stack-name $1 " "$STUB_AWS_LOG"
}}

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
        case " $STUB_DENIED_STACKS " in
            *" $stack "*)
                printf '%s\\n' "An error occurred (AccessDeniedException) when calling the DescribeStacks operation: User: arn:aws:iam::{ACCOUNT_ID}:role/teardown is not authorized to perform: cloudformation:DescribeStacks" >&2
                exit 254
                ;;
        esac
        # A stack named here answers normally until its deletion is requested and
        # is throttled from then on: the shape #869 reported, where the re-check
        # after a failed wait cannot reach CloudFormation at all.
        case " $STUB_THROTTLED_AFTER_DELETE " in
            *" $stack "*)
                if deletion_requested "$stack"; then
                    printf '%s\\n' "An error occurred (Throttling) when calling the DescribeStacks operation (reached max retries: 2): Rate exceeded" >&2
                    exit 254
                fi
                ;;
        esac
        # A stack named here stops existing once its deletion is requested, so a
        # re-check gets CloudFormation's explicit stack-does-not-exist answer.
        case " $STUB_GONE_AFTER_DELETE " in
            *" $stack "*)
                if deletion_requested "$stack"; then
                    printf '%s\\n' "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id $stack does not exist" >&2
                    exit 254
                fi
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
    "cloudformation wait")
        case " $STUB_WAIT_FAILURES " in
            *" $stack "*)
                printf '%s\\n' "Waiter StackDeleteComplete failed: Max attempts exceeded" >&2
                exit 255
                ;;
        esac
        ;;
    "s3api head-bucket")
        exit 254
        ;;
    "bedrock-agentcore-control list-agent-runtimes")
        printf '%s\\n' "$STUB_ORPHAN_RUNTIMES"
        ;;
    "bedrock-agentcore-control list-memories")
        printf '%s\\n' "$STUB_ORPHAN_MEMORIES"
        ;;
    "bedrock-agentcore-control delete-memory"|"bedrock-agentcore-control delete-agent-runtime")
        case " $STUB_DENIED_DELETES " in
            *" $resource_id "*)
                printf '%s\\n' "An error occurred (AccessDeniedException) when calling the $2 operation: User: arn:aws:iam::{ACCOUNT_ID}:role/teardown is not authorized to perform it" >&2
                exit 254
                ;;
        esac
        case " $STUB_MISSING_DELETES " in
            *" $resource_id "*)
                printf '%s\\n' "An error occurred (ResourceNotFoundException) when calling the $2 operation: $resource_id not found" >&2
                exit 254
                ;;
        esac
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

    def install_real_kb_helper(self) -> None:
        """Swap the logging stub for the Knowledge Base helper the parent ships."""
        _write_executable(self.kb_helper, TEARDOWN_KB_SH.read_text(encoding="utf-8"))

    def write_state(self, region: str | None, memory_id: str | None = None) -> None:
        """Write a deployment state file; ``None`` records no runtime ARN.

        ``memory_id`` records an AgentCore Memory for Step 4 to delete; without
        one the script reports no memory ID in the configuration.
        """
        self.state_file.write_text("agents:\n  gameagentruntime: {}\n", encoding="utf-8")
        self.state_arn = (
            "null" if region is None
            else f"arn:aws:bedrock-agentcore:{region}:{ACCOUNT_ID}:runtime/{RUNTIME_ID}"
        )
        self.state_memory_id = "null" if memory_id is None else memory_id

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
        wait_failures: tuple[str, ...] = (),
        throttled_after_delete: tuple[str, ...] = (),
        gone_after_delete: tuple[str, ...] = (),
        runtime_lookup: str = "not_found",
        denied_deletes: tuple[str, ...] = (),
        missing_deletes: tuple[str, ...] = (),
        orphan_runtimes: tuple[str, ...] = (),
        orphan_memories: tuple[str, ...] = (),
        uv_exit: str = "0",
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
                "STUB_WAIT_FAILURES": " ".join(wait_failures),
                "STUB_THROTTLED_AFTER_DELETE": " ".join(throttled_after_delete),
                "STUB_GONE_AFTER_DELETE": " ".join(gone_after_delete),
                "STUB_RUNTIME_LOOKUP": runtime_lookup,
                "STUB_DENIED_DELETES": " ".join(denied_deletes),
                "STUB_MISSING_DELETES": " ".join(missing_deletes),
                "STUB_ORPHAN_RUNTIMES": " ".join(orphan_runtimes),
                "STUB_ORPHAN_MEMORIES": " ".join(orphan_memories),
                "STUB_UV_EXIT": uv_exit,
                "STUB_YQ_EXIT": getattr(self, "yq_exit", "0"),
                "STUB_STATE_ARN": getattr(self, "state_arn", "null"),
                "STUB_STATE_MEMORY_ID": getattr(self, "state_memory_id", "null"),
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


class TeardownAgentCoreMemoryTests(_TeardownTestCase):
    """A Memory deletion that failed is not a Memory that is gone (#868).

    Step 4 ran ``delete-memory`` as ``... 2>/dev/null && echo deleted || echo
    "Memory already deleted or not found"``, so an AccessDenied or a throttled
    answer read as "already deleted". The state file was then removed and the
    run still exited 0 with "teardown completed successfully", leaving a Memory
    that was still there and still billing, with nothing to retry from.
    """

    def test_a_denied_memory_deletion_is_reported_as_an_incomplete_teardown(self) -> None:
        self.write_state("us-west-2", memory_id=MEMORY_ID)
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            denied_deletes=(MEMORY_ID,),
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertNotIn("Memory already deleted or not found", result.stdout)
        self.assertIn(f"Could not delete AgentCore Memory {MEMORY_ID}", result.stdout)
        self.assertIn("AgentCore Memory: the deletion could not be confirmed.", result.stdout)
        self.assertIn("Keeping .bedrock_agentcore.yaml", result.stdout)
        self.assertTrue(
            self.state_file.exists(),
            "an unconfirmed Memory deletion must leave the retry state in place",
        )

    def test_a_memory_the_cli_confirms_gone_completes_the_teardown(self) -> None:
        """Control: a deleted Memory, and one that answers not found, both pass.

        Reporting every Memory as unresolved would be its own bug, so both
        confirmed answers are pinned here. Both already hold on main.
        """
        for expected, missing_deletes in (
            ("Memory deleted", ()),
            ("Memory already deleted or not found", (MEMORY_ID,)),
        ):
            with self.subTest(expected):
                self.write_state("us-west-2", memory_id=MEMORY_ID)
                result = self.run_teardown(
                    region="us-west-2",
                    existing_stacks=ALL_STACKS,
                    missing_deletes=missing_deletes,
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)
                self.assertIn(SUCCESS, result.stdout)
                self.assertFalse(self.state_file.exists())


class TeardownOrphanSweepTests(_TeardownTestCase):
    """An orphan the sweep could not delete keeps the run incomplete (#868).

    The sweep's ``Could not delete runtime`` and ``Could not delete memory``
    branches only printed a warning, so a denied orphan deletion left the
    resource running and the run still reported success.
    """

    def test_a_denied_orphan_deletion_makes_the_run_incomplete(self) -> None:
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            orphan_runtimes=(ORPHAN_RUNTIME_ID,),
            orphan_memories=(ORPHAN_MEMORY_ID,),
            denied_deletes=(ORPHAN_RUNTIME_ID, ORPHAN_MEMORY_ID),
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn(f"Could not delete orphaned runtime {ORPHAN_RUNTIME_ID}", result.stdout)
        self.assertIn(f"Could not delete orphaned memory {ORPHAN_MEMORY_ID}", result.stdout)
        left_in_place = result.stdout.split("Orphaned AgentCore resources left in place:")[1]
        self.assertIn(ORPHAN_RUNTIME_ID, left_in_place)
        self.assertIn(ORPHAN_MEMORY_ID, left_in_place)

    def test_orphans_the_sweep_deleted_do_not_make_the_run_incomplete(self) -> None:
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=ALL_STACKS,
            orphan_runtimes=(ORPHAN_RUNTIME_ID,),
            orphan_memories=(ORPHAN_MEMORY_ID,),
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Orphaned runtime deleted", result.stdout)
        self.assertIn("Orphaned memory deleted", result.stdout)
        self.assertIn(SUCCESS, result.stdout)
        self.assertNotIn("left in place", result.stdout)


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


class KnowledgeBaseDeletionVerificationTests(_TeardownTestCase):
    """After a failed wait, only a confirmed absence is a deletion (#869).

    When ``wait stack-delete-complete`` failed, the helper re-checked with
    ``describe-stacks ... &>/dev/null`` and read any failure of that call as
    proof the stack was gone. A throttled or denied re-check therefore printed
    "KB torn down (verified)", recorded ``deleted``, and the parent teardown
    reported success for a Knowledge Base stack that still existed.
    """

    def test_a_throttled_recheck_after_a_failed_wait_is_not_a_deletion(self) -> None:
        self.install_real_kb_helper()
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=(KB_STACK,),
            wait_failures=(KB_STACK,),
            throttled_after_delete=(KB_STACK,),
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertNotIn("KB torn down (verified)", result.stdout)
        self.assertNotIn("Stacks deleted:", result.stdout)
        self.assertIn(f"Could not verify that {KB_STACK} was deleted", result.stdout)
        self.assertIn(f"Stacks that could not be checked: {KB_STACK}", result.stdout)

    def test_a_failed_wait_with_a_confirmed_absence_is_still_a_deletion(self) -> None:
        """Control: the explicit does-not-exist answer still counts as deleted."""
        self.install_real_kb_helper()
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=(KB_STACK,),
            wait_failures=(KB_STACK,),
            gone_after_delete=(KB_STACK,),
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("KB torn down (verified)", result.stdout)
        self.assertIn(f"Stacks deleted: {KB_STACK}", result.stdout)
        self.assertIn(SUCCESS, result.stdout)

    def test_a_failed_wait_on_a_stack_that_still_answers_is_incomplete(self) -> None:
        """Control: a stack the re-check still sees was not deleted."""
        self.install_real_kb_helper()
        result = self.run_teardown(
            region="us-west-2",
            existing_stacks=(KB_STACK,),
            wait_failures=(KB_STACK,),
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)
        self.assertIn("stack deletion failed - stack still exists!", result.stdout)
        self.assertIn(f"Stacks that could not be checked: {KB_STACK}", result.stdout)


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
