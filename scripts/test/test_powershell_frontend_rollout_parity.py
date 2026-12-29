"""Static parity checks: PowerShell frontend rollout matches scripts/deploy.sh (issue #730).

Both deployment paths must roll out a uniquely tagged frontend image and raise the
ECS Express load balancer idle timeout above the agent wall-clock budget.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SH = (PROJECT_ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
DEPLOY_PS1 = (PROJECT_ROOT / "scripts" / "powershell" / "Public" / "Deploy-GameAgent.ps1").read_text(encoding="utf-8")


class PowerShellFrontendRolloutParityTest(unittest.TestCase):
    def test_unique_image_tag_is_built_pushed_and_passed_to_the_stack(self):
        self.assertIn('FRONTEND_IMAGE_TAG="deploy-$(git', DEPLOY_SH)
        self.assertRegex(DEPLOY_PS1, r'\$frontendImageTag = "deploy-\$shortSha-\$\(Get-Date -Format \'yyyyMMddHHmmss\'\)"')
        self.assertIn('-t "${frontendEcrRepo}:$frontendImageTag"', DEPLOY_PS1)
        self.assertIn('docker push "${frontendEcrRepo}:$frontendImageTag"', DEPLOY_PS1)
        frontend_call = re.search(
            r'Deploy-Stack -StackName "\$ProjectName-frontend".*?-Params @\((.*?)\)\s*\n', DEPLOY_PS1, re.S
        )
        self.assertIsNotNone(frontend_call, "frontend Deploy-Stack call not found")
        self.assertIn('"ImageTag=$frontendImageTag"', frontend_call.group(1))

    def test_docker_exit_codes_are_checked_and_git_is_optional(self):
        self.assertEqual(len(re.findall(r"if \(\$LASTEXITCODE -ne 0\) \{ throw [^}]*docker (?:build|push)", DEPLOY_PS1)), 3)
        self.assertRegex(DEPLOY_PS1, r"try \{ \$shortSha = \(git -C \$repoRoot rev-parse")

    def test_idle_timeout_matches_deploy_sh_value(self):
        sh_value = re.search(r"idle_timeout\.timeout_seconds,Value=(\d+)", DEPLOY_SH)
        ps_value = re.search(r"idle_timeout\.timeout_seconds,Value=(\d+)", DEPLOY_PS1)
        self.assertIsNotNone(sh_value)
        self.assertIsNotNone(ps_value, "PowerShell deploy must raise the ALB idle timeout")
        self.assertEqual(sh_value.group(1), ps_value.group(1))
        self.assertGreater(int(ps_value.group(1)), 185)
        # The call must sit under the guard that skips an absent ALB ARN, not a never-run branch.
        guard = re.search(
            r"if \(\$frontendAlbArn -and \$frontendAlbArn -ne 'None'\) \{(.*?)\n        \}\n", DEPLOY_PS1, re.S
        )
        self.assertIsNotNone(guard, "idle-timeout guard not found")
        self.assertIn("idle_timeout.timeout_seconds,Value=190", guard.group(1))
        self.assertIn("ALB idle timeout applied", guard.group(1))

    def test_idle_timeout_is_set_before_security_stack_uses_the_alb(self):
        idle = DEPLOY_PS1.index("idle_timeout.timeout_seconds")
        security = DEPLOY_PS1.index('-StackName "$ProjectName-security"')
        self.assertLess(idle, security)


if __name__ == "__main__":
    unittest.main()
