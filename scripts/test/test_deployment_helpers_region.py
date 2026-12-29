"""Region selection in the deployment-detection helpers (#890).

``scripts/infrastructure/check-deployment.sh`` passed ``--region us-west-2`` to
every AWS call, so ``scripts/test/ai-evals.sh`` and
``scripts/test/resolve-deployment-targets.sh`` reported a deployment made with
``AWS_REGION=<another Region>`` as missing. ``validate-deployment.sh`` read the
profile's configured Region instead, which ``scripts/deploy.sh`` ignores. What is
checked here:

- check-deployment.sh sends every AWS call to the exported ``AWS_REGION`` and
  otherwise to ``us-west-2``, and never reads ``AWS_DEFAULT_REGION`` or the
  profile's Region, for each of its ``check``, ``urls`` and ``status`` modes.
- validate-deployment.sh sends every AWS call, including the ones without
  ``--region``, to that same Region, and passes it to check-exporter-auth.sh.
- Both helpers reject a malformed ``AWS_REGION`` and name the Region when no
  deployment is found.
- The helpers and check-exporter-auth.sh carry the same Region selector line as
  deploy.sh, and that line resolves the same Region as deploy.sh's over one
  matrix of environments.

The scripts run against offline ``aws`` and ``yq`` stubs ahead of PATH, so
nothing here uses credentials or AWS resources. All identifiers are synthetic.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SH = PROJECT_ROOT / "scripts" / "deploy.sh"
CHECK_DEPLOYMENT = PROJECT_ROOT / "scripts" / "infrastructure" / "check-deployment.sh"
VALIDATE_DEPLOYMENT = PROJECT_ROOT / "validate-deployment.sh"
CHECK_EXPORTER_AUTH = PROJECT_ROOT / "scripts" / "infrastructure" / "check-exporter-auth.sh"

RUNTIME_ID = "gameagentruntime-AbCdEf1234"
RUNTIME_ARN = f"arn:aws:bedrock-agentcore:eu-west-1:123456789012:runtime/{RUNTIME_ID}"

# Offline aws stub. It records every call, and the Region variables it saw in a
# parallel log, and answers a profile Region lookup from STUB_CONFIGURED_REGION.
# Every other call succeeds unless STUB_AWS_FAIL is set. When STUB_DEPLOYED_REGION
# is set, the runtime exists only in that Region.
AWS_STUB = """#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_AWS_LOG"
printf '%s %s\\n' "${AWS_REGION-<unset>}" "${AWS_DEFAULT_REGION-<unset>}" >> "$STUB_AWS_ENV_LOG"
if [ -n "$STUB_AWS_FAIL" ]; then
    exit 254
fi
if [ "$1 $2" = "configure get" ]; then
    if [ -n "$STUB_CONFIGURED_REGION" ]; then
        printf '%s\\n' "$STUB_CONFIGURED_REGION"
        exit 0
    fi
    exit 1
fi
if [ "$1 $2" = "bedrock-agentcore-control get-agent-runtime" ] && [ -n "$STUB_DEPLOYED_REGION" ]; then
    previous=""
    for argument in "$@"; do
        if [ "$previous" = "--region" ] && [ "$argument" != "$STUB_DEPLOYED_REGION" ]; then
            exit 254
        fi
        previous="$argument"
    done
fi
if [ "$1 $2" = "logs filter-log-events" ]; then
    case " $* " in
        *" --log-stream-names "*) printf '%s\\n' '[{"timestamp": 1700000000000, "body": "example"}]' ;;
        *) printf '%s\\n' '[]' ;;
    esac
    exit 0
fi
if [ "$1 $2" = "cloudformation describe-stacks" ]; then
    printf '%s\\n' ga-example.ecs.eu-west-1.on.aws
    exit 0
fi
printf '%s\\n' '{}'
"""

YQ_STUB = f"""#!/bin/bash
case "$2" in
    *agent_id*) printf '%s\\n' '{RUNTIME_ID}' ;;
    *agent_arn*) printf '%s\\n' '{RUNTIME_ARN}' ;;
esac
"""

ENVIRONMENTS = (
    ("nothing set", {}),
    ("AWS_REGION set", {"AWS_REGION": "eu-west-1"}),
    ("AWS_DEFAULT_REGION set", {"AWS_DEFAULT_REGION": "eu-central-1"}),
    ("both exported", {"AWS_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "eu-central-1"}),
    ("a profile Region", {"STUB_CONFIGURED_REGION": "ap-southeast-2"}),
    ("a profile Region and AWS_REGION", {"STUB_CONFIGURED_REGION": "ap-southeast-2", "AWS_REGION": "eu-west-1"}),
)


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _region_selector(script: Path) -> list[str]:
    """The lines of a script that resolve AWS_REGION, in order."""
    return [
        line
        for line in script.read_text(encoding="utf-8").splitlines()
        if line.startswith('AWS_REGION="${AWS_REGION')
    ]


class _StubbedCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gbaw-helper-region-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        _write_executable(self.bin_dir / "aws", AWS_STUB)
        _write_executable(self.bin_dir / "yq", YQ_STUB)
        self.tree = self.root / "repo"
        (self.tree / "backend").mkdir(parents=True)
        (self.tree / "backend" / ".bedrock_agentcore.yaml").write_text(
            "agents:\n  gameagentruntime: {}\n", encoding="utf-8"
        )
        self.aws_log = self.root / "aws.log"
        self.aws_log.write_text("", encoding="utf-8")
        self.aws_env_log = self.root / "aws-env.log"
        self.aws_env_log.write_text("", encoding="utf-8")

    def reset_logs(self) -> None:
        self.aws_log.write_text("", encoding="utf-8")
        self.aws_env_log.write_text("", encoding="utf-8")

    def env(self, overrides: dict[str, str]) -> dict[str, str]:
        env = os.environ.copy()
        for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "GBAW_AGENTCORE_CONFIG_FILE"):
            env.pop(name, None)
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env['PATH']}",
                "STUB_AWS_LOG": str(self.aws_log),
                "STUB_AWS_ENV_LOG": str(self.aws_env_log),
                "STUB_CONFIGURED_REGION": "",
                "STUB_AWS_FAIL": "",
                "STUB_DEPLOYED_REGION": "",
            }
        )
        env.update(overrides)
        return env

    def aws_calls(self) -> list[str]:
        return self.aws_log.read_text(encoding="utf-8").splitlines()

    def unreachable_region_calls(self, expected: str) -> list[str]:
        """Logged calls that the AWS CLI could send somewhere other than ``expected``.

        A call is safe when its ``--region`` is ``expected``. Without ``--region``
        the CLI uses AWS_REGION (CLI v2), then AWS_DEFAULT_REGION, then the
        profile's Region, so both variables must be exported as ``expected``.
        """
        calls = self.aws_calls()
        environments = self.aws_env_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), len(environments))
        stray = []
        for call, environment in zip(calls, environments):
            arguments = call.split()
            if "--region" in arguments[:-1]:
                if arguments[arguments.index("--region") + 1] != expected:
                    stray.append(call)
            elif environment.split() != [expected, expected]:
                stray.append(f"{call}  [AWS_REGION AWS_DEFAULT_REGION = {environment}]")
        return stray

    def regions_passed_to_aws(self) -> set[str]:
        regions = set()
        for call in self.aws_calls():
            arguments = call.split()
            for index, argument in enumerate(arguments[:-1]):
                if argument == "--region":
                    regions.add(arguments[index + 1])
        return regions


class CheckDeploymentRegionTests(_StubbedCase):
    """check-deployment.sh targets deploy.sh's Region in every mode."""

    def run_check(self, mode: str, overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
        self.reset_logs()
        return subprocess.run(
            ["bash", str(CHECK_DEPLOYMENT), mode],
            cwd=self.tree,
            env=self.env(overrides),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_every_aws_call_uses_the_exported_region_or_us_west_2(self) -> None:
        for mode in ("check", "urls", "status"):
            for description, overrides in ENVIRONMENTS:
                expected = overrides.get("AWS_REGION", "us-west-2")
                with self.subTest(mode=mode, environment=description):
                    result = self.run_check(mode, overrides)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertTrue(self.aws_calls(), "check-deployment.sh made no AWS call")
                    self.assertEqual(self.regions_passed_to_aws(), {expected})
                    self.assertFalse(
                        [call for call in self.aws_calls() if call.startswith("configure get")],
                        "the profile's Region must not be read",
                    )

    def test_a_deployment_in_another_region_is_detected(self) -> None:
        deployed = {"STUB_DEPLOYED_REGION": "eu-west-1"}
        result = self.run_check("urls", {"AWS_REGION": "eu-west-1", **deployed})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DEPLOYED=true", result.stdout)
        self.assertIn(f"RUNTIME_ID={RUNTIME_ID}", result.stdout)
        # The same runtime is not found from the default Region.
        self.assertEqual(self.run_check("urls", deployed).returncode, 1)

    def test_a_missing_deployment_points_at_the_configured_region(self) -> None:
        # The stub config's runtime ARN names eu-west-1.
        for mode in ("check", "urls", "status"):
            with self.subTest(mode=mode):
                result = self.run_check(mode, {"STUB_DEPLOYED_REGION": "eu-west-1"})
                self.assertIn("export AWS_REGION=eu-west-1", result.stderr)

    def test_a_failed_lookup_in_the_configured_region_mentions_credentials(self) -> None:
        result = self.run_check("check", {"AWS_REGION": "eu-west-1", "STUB_AWS_FAIL": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("check AWS_PROFILE and credentials", result.stderr)
        self.assertNotIn("export AWS_REGION=", result.stderr)

    def test_region_names_outside_the_commercial_pattern_are_accepted(self) -> None:
        for region in ("us-gov-west-1", "cn-north-1", "us-isob-east-1", "eusc-de-east-1"):
            with self.subTest(region=region):
                result = self.run_check("check", {"AWS_REGION": region})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.regions_passed_to_aws(), {region})

    def test_no_region_is_hardcoded(self) -> None:
        self.assertNotIn("--region us-west-2", CHECK_DEPLOYMENT.read_text(encoding="utf-8"))

    def test_the_exported_region_reaches_every_aws_call(self) -> None:
        for mode in ("check", "urls", "status"):
            for description, overrides in ENVIRONMENTS:
                expected = overrides.get("AWS_REGION", "us-west-2")
                with self.subTest(mode=mode, environment=description):
                    self.run_check(mode, overrides)
                    self.assertEqual(self.unreachable_region_calls(expected), [])

    def test_a_missing_deployment_names_the_region(self) -> None:
        for mode, stream in (("check", "stdout"), ("urls", "stderr"), ("status", "stdout")):
            with self.subTest(mode=mode):
                result = self.run_check(mode, {"AWS_REGION": "eu-west-1", "STUB_AWS_FAIL": "1"})
                self.assertIn("Region eu-west-1", getattr(result, stream))
        self.assertEqual(self.run_check("urls", {"STUB_AWS_FAIL": "1"}).stdout, "DEPLOYED=false\n")

    def test_a_malformed_region_is_rejected_before_any_aws_call(self) -> None:
        for region in ("eu-west", "EU-WEST-1", "eu-west-1; true", "--debug"):
            with self.subTest(region=region):
                result = self.run_check("check", {"AWS_REGION": region})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("invalid AWS_REGION", result.stderr)
                self.assertEqual(self.aws_calls(), [])


# Stands in for check-exporter-auth.sh in the validate-deployment.sh tree and
# records the Region variables it was given.
EXPORTER_STUB = """#!/bin/bash
printf '%s %s\\n' "${AWS_REGION-<unset>}" "${AWS_DEFAULT_REGION-<unset>}" >> "$STUB_EXPORTER_LOG"
echo 'ADOT exporter auth: OK'
"""


class ValidateDeploymentRegionTests(_StubbedCase):
    """validate-deployment.sh checks deploy.sh's Region on every AWS call."""

    def setUp(self) -> None:
        super().setUp()
        _write_executable(self.bin_dir / "curl", "#!/bin/bash\nexit 0\n")
        script = self.tree / "validate-deployment.sh"
        script.write_text(VALIDATE_DEPLOYMENT.read_text(encoding="utf-8"), encoding="utf-8")
        script.chmod(0o755)
        (self.tree / "scripts" / "infrastructure").mkdir(parents=True)
        _write_executable(self.tree / "scripts" / "infrastructure" / "check-exporter-auth.sh", EXPORTER_STUB)
        (self.tree / "backend" / ".env.local").write_text(
            "GBAW_GAMELIFT_KB_ID=EXAMPLEKB01\nGBAW_EKS_KB_ID=EXAMPLEKB02\nGBAW_COST_KB_ID=EXAMPLEKB03\n",
            encoding="utf-8",
        )
        self.exporter_log = self.root / "exporter.log"

    def run_validate(self, overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
        self.reset_logs()
        self.exporter_log.write_text("", encoding="utf-8")
        env = self.env(overrides)
        env["STUB_EXPORTER_LOG"] = str(self.exporter_log)
        return subprocess.run(
            ["./validate-deployment.sh"],
            cwd=self.tree,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_every_aws_call_targets_the_exported_region_or_us_west_2(self) -> None:
        for description, overrides in ENVIRONMENTS:
            expected = overrides.get("AWS_REGION", "us-west-2")
            with self.subTest(environment=description):
                result = self.run_validate(overrides)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                calls = self.aws_calls()
                # 7 stacks, the runtime, the frontend URL, the User Pool and the Guardrail.
                self.assertEqual(len(calls), 13, calls)
                self.assertEqual(self.unreachable_region_calls(expected), [])
                self.assertEqual(
                    self.exporter_log.read_text(encoding="utf-8").splitlines(),
                    [f"{expected} {expected}"],
                )

    def test_a_malformed_region_is_rejected_before_any_aws_call(self) -> None:
        result = self.run_validate({"AWS_REGION": "not-a-region"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("invalid AWS_REGION", result.stderr)
        self.assertEqual(self.aws_calls(), [])

    def test_the_output_names_the_region(self) -> None:
        result = self.run_validate({"AWS_REGION": "eu-west-1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Region: eu-west-1", result.stdout)

    def test_failed_checks_reach_the_summary_and_name_the_region(self) -> None:
        result = self.run_validate({"AWS_REGION": "eu-west-1", "STUB_AWS_FAIL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Results:", result.stdout)
        self.assertIn("Region eu-west-1", result.stderr)

    def test_a_first_failure_after_passing_checks_does_not_abort_the_run(self) -> None:
        # Every stack passes, so FAIL is still 0 when the missing AgentCore
        # config is counted; a bare ((FAIL++)) would end the run there.
        (self.tree / "backend" / ".bedrock_agentcore.yaml").unlink()
        result = self.run_validate({})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(".bedrock_agentcore.yaml not found", result.stdout)
        self.assertIn("Results:", result.stdout)
        self.assertIn("1 failed", result.stdout)

    def test_no_bare_counter_increment_remains(self) -> None:
        text = VALIDATE_DEPLOYMENT.read_text(encoding="utf-8")
        for counter in ("PASS", "FAIL", "WARN"):
            with self.subTest(counter=counter):
                self.assertNotIn(f"(({counter}++))", text)


# Stands in for `uv run python` (the classifier) so check-exporter-auth.sh runs
# offline. It reads nothing and reports a clean result.
UV_STUB = """#!/bin/bash
cat > /dev/null
echo 'ADOT exporter auth: OK'
"""


class CheckExporterAuthRegionTests(_StubbedCase):
    """The real check-exporter-auth.sh sends its log queries to deploy.sh's Region."""

    def setUp(self) -> None:
        super().setUp()
        _write_executable(self.bin_dir / "uv", UV_STUB)

    def run_exporter(self, overrides: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
        self.reset_logs()
        return subprocess.run(
            ["bash", str(CHECK_EXPORTER_AUTH), "--runtime-id", RUNTIME_ID, *arguments],
            cwd=self.tree,
            env=self.env(overrides),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_every_log_query_uses_the_exported_region_or_us_west_2(self) -> None:
        for description, overrides in ENVIRONMENTS:
            expected = overrides.get("AWS_REGION", "us-west-2")
            with self.subTest(environment=description):
                result = self.run_exporter(overrides)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                # The exporter-stream query, then one cold-start window query.
                self.assertEqual(len(self.aws_calls()), 2, self.aws_calls())
                self.assertEqual(self.regions_passed_to_aws(), {expected})
                self.assertEqual(self.unreachable_region_calls(expected), [])

    def test_a_malformed_region_is_rejected_before_any_aws_call(self) -> None:
        for region in ("eu-west-1; true", "--debug"):
            with self.subTest(region=region):
                result = self.run_exporter({"AWS_REGION": region})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("invalid AWS_REGION", result.stderr)
                self.assertEqual(self.aws_calls(), [])

    def test_lookback_hours_must_be_a_bounded_integer(self) -> None:
        marker = self.root / "injected"
        for value in ("0", "721", "2x", f"BASH_VERSINFO[$(touch {marker})0]"):
            with self.subTest(value=value):
                result = self.run_exporter({}, "--lookback-hours", value)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("--lookback-hours", result.stderr)
                self.assertEqual(self.aws_calls(), [])
                self.assertFalse(marker.exists(), "the value was evaluated as shell code")

    def test_an_option_without_a_value_is_rejected(self) -> None:
        result = subprocess.run(
            ["bash", str(CHECK_EXPORTER_AUTH), "--lookback-hours"],
            cwd=self.tree,
            env=self.env({}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("Missing value", result.stderr)


class HelperSelectorAgreementTests(_StubbedCase):
    """The helpers resolve the Region with deploy.sh's own selector line."""

    def resolve(self, script: Path, overrides: dict[str, str]) -> str:
        selector = _region_selector(script)
        self.assertTrue(selector, f"no AWS_REGION selector found in {script.name}; the test needs updating")
        program = "\n".join(selector) + '\nprintf "%s\\n" "$AWS_REGION"\n'
        # -eu reproduces validate-deployment.sh's `set -euo pipefail`.
        result = subprocess.run(
            ["bash", "-eu", "-c", program],
            env=self.env(overrides),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"{script.name}: {result.stderr}")
        return result.stdout.strip()

    def test_the_helpers_use_deploys_selector(self) -> None:
        for script in (CHECK_DEPLOYMENT, VALIDATE_DEPLOYMENT, CHECK_EXPORTER_AUTH):
            with self.subTest(script.name):
                self.assertEqual(_region_selector(script), _region_selector(DEPLOY_SH))

    def test_the_selectors_agree_on_every_environment(self) -> None:
        for script in (CHECK_DEPLOYMENT, VALIDATE_DEPLOYMENT, CHECK_EXPORTER_AUTH):
            for description, overrides in ENVIRONMENTS:
                with self.subTest(script=script.name, environment=description):
                    self.assertEqual(self.resolve(script, overrides), self.resolve(DEPLOY_SH, overrides))
                    self.assertEqual(self.resolve(script, overrides), overrides.get("AWS_REGION", "us-west-2"))

    def test_no_helper_reads_the_profile_region(self) -> None:
        for script in (CHECK_DEPLOYMENT, VALIDATE_DEPLOYMENT, CHECK_EXPORTER_AUTH):
            with self.subTest(script.name):
                self.assertNotIn("aws configure get region", script.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
