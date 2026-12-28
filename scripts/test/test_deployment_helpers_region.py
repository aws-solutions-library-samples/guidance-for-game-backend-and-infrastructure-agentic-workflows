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
- Both helpers carry the same Region selector line as deploy.sh, and that line
  resolves the same Region as deploy.sh's over one matrix of environments.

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

RUNTIME_ID = "gameagentruntime-AbCdEf1234"
RUNTIME_ARN = f"arn:aws:bedrock-agentcore:eu-west-1:123456789012:runtime/{RUNTIME_ID}"

# Offline aws stub. It records every call and answers a profile Region lookup
# from STUB_CONFIGURED_REGION; every other call succeeds.
AWS_STUB = """#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_AWS_LOG"
if [ "$1 $2" = "configure get" ]; then
    if [ -n "$STUB_CONFIGURED_REGION" ]; then
        printf '%s\\n' "$STUB_CONFIGURED_REGION"
        exit 0
    fi
    exit 1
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

    def env(self, overrides: dict[str, str]) -> dict[str, str]:
        env = os.environ.copy()
        for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "GBAW_AGENTCORE_CONFIG_FILE"):
            env.pop(name, None)
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env['PATH']}",
                "STUB_AWS_LOG": str(self.aws_log),
                "STUB_CONFIGURED_REGION": "",
            }
        )
        env.update(overrides)
        return env

    def aws_calls(self) -> list[str]:
        return self.aws_log.read_text(encoding="utf-8").splitlines()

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
        self.aws_log.write_text("", encoding="utf-8")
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
        result = self.run_check("urls", {"AWS_REGION": "eu-west-1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DEPLOYED=true", result.stdout)
        self.assertIn(f"RUNTIME_ID={RUNTIME_ID}", result.stdout)

    def test_no_region_is_hardcoded(self) -> None:
        self.assertNotIn("--region us-west-2", CHECK_DEPLOYMENT.read_text(encoding="utf-8"))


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
        for script in (CHECK_DEPLOYMENT, VALIDATE_DEPLOYMENT):
            with self.subTest(script.name):
                self.assertEqual(_region_selector(script), _region_selector(DEPLOY_SH))

    def test_the_selectors_agree_on_every_environment(self) -> None:
        for script in (CHECK_DEPLOYMENT, VALIDATE_DEPLOYMENT):
            for description, overrides in ENVIRONMENTS:
                with self.subTest(script=script.name, environment=description):
                    self.assertEqual(self.resolve(script, overrides), self.resolve(DEPLOY_SH, overrides))
                    self.assertEqual(self.resolve(script, overrides), overrides.get("AWS_REGION", "us-west-2"))

    def test_validate_no_longer_reads_the_profile_region(self) -> None:
        self.assertNotIn("aws configure get region", VALIDATE_DEPLOYMENT.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
