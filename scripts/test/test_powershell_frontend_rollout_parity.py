"""Static parity checks: PowerShell frontend rollout matches scripts/deploy.sh (issue #730).

Both deployment paths must roll out a uniquely tagged frontend image and raise the
ECS Express load balancer idle timeout above the agent wall-clock budget. Argument
binding and the git fallback are exercised behaviorally by the Pester tests for
Get-GameAgentFrontendImageTag and Set-GameAgentAlbIdleTimeout.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PS_ROOT = PROJECT_ROOT / "scripts" / "powershell"
DEPLOY_SH = (PROJECT_ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
DEPLOY_PS1 = (PS_ROOT / "Public" / "Deploy-GameAgent.ps1").read_text(encoding="utf-8")
IMAGE_TAG_PS1 = (PS_ROOT / "Private" / "Get-GameAgentFrontendImageTag.ps1").read_text(encoding="utf-8")
IDLE_TIMEOUT_PS1 = (PS_ROOT / "Private" / "Set-GameAgentAlbIdleTimeout.ps1").read_text(encoding="utf-8")


class PowerShellFrontendRolloutParityTest(unittest.TestCase):
    def test_unique_image_tag_is_built_pushed_and_passed_to_the_stack(self):
        self.assertIn('FRONTEND_IMAGE_TAG="deploy-$(git', DEPLOY_SH)
        self.assertIn("$frontendImageTag = Get-GameAgentFrontendImageTag -RepoRoot $repoRoot", DEPLOY_PS1)
        self.assertIn("\"deploy-$shortSha-$($Timestamp.ToString('yyyyMMddHHmmss'))\"", IMAGE_TAG_PS1)
        self.assertIn("$shortSha = 'manual'", IMAGE_TAG_PS1)
        self.assertIn('-t "${frontendEcrRepo}:$frontendImageTag"', DEPLOY_PS1)
        self.assertIn('docker push "${frontendEcrRepo}:$frontendImageTag"', DEPLOY_PS1)
        frontend_call = re.search(
            r'Deploy-Stack -StackName "\$ProjectName-frontend".*?-Params @\((.*?)\)\s*\n', DEPLOY_PS1, re.S
        )
        self.assertIsNotNone(frontend_call, "frontend Deploy-Stack call not found")
        self.assertIn('"ImageTag=$frontendImageTag"', frontend_call.group(1))

    def test_every_docker_command_checks_its_exit_code(self):
        lines = DEPLOY_PS1.splitlines()
        invocations = [
            i for i, line in enumerate(lines) if re.match(r"\s*(?:\$\w+ \| )?docker (?:login|build|push)\b", line)
        ]
        self.assertEqual(len(invocations), 4, [lines[i] for i in invocations])
        for i in invocations:
            self.assertRegex(lines[i + 1], r"if \(\$LASTEXITCODE -ne 0\) \{ throw ", f"unchecked: {lines[i].strip()}")

    def test_idle_timeout_matches_deploy_sh_value(self):
        sh_value = re.search(r"idle_timeout\.timeout_seconds,Value=(\d+)", DEPLOY_SH)
        self.assertIsNotNone(sh_value)
        ps_call = re.search(
            r"if \(\$frontendAlbArn -and \$frontendAlbArn -ne 'None'\) \{(.*?)Deploy-Stack -StackName \"\$ProjectName-security\"",
            DEPLOY_PS1,
            re.S,
        )
        self.assertIsNotNone(ps_call, "idle-timeout guard not found before the security stack")
        ps_value = re.search(r"Set-GameAgentAlbIdleTimeout .*?-TimeoutSeconds (\d+)", ps_call.group(1), re.S)
        self.assertIsNotNone(ps_value, "PowerShell deploy must raise the ALB idle timeout")
        self.assertEqual(sh_value.group(1), ps_value.group(1))
        self.assertGreater(int(ps_value.group(1)), 185)
        self.assertIn("ALB idle timeout applied", ps_call.group(1))
        # The attribute must reach the CLI as one element of an argument array. An
        # unquoted Key=...,Value=... on a PowerShell command line is an array literal.
        self.assertIn("'--attributes', \"Key=idle_timeout.timeout_seconds,Value=$TimeoutSeconds\"", IDLE_TIMEOUT_PS1)
        self.assertNotRegex(DEPLOY_PS1, r"--attributes\s+Key=")


if __name__ == "__main__":
    unittest.main()
