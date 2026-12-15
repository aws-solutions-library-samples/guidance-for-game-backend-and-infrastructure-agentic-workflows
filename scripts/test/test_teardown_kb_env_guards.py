"""Regression guards for the names teardown-kb.sh removes from backend/.env.local.

Ported from the closed #877 at JP's request on #879. They live in their own file
so the follow-ups to #879 do not collide in test_teardown_region_and_summary.py,
and they reuse that module's throwaway-tree harness rather than copying its stubs.

Two things have to keep holding, and #879's three cases pin neither:

* The sed address the helper builds is anchored with ``^``, so a variable whose
  name merely *ends* in a Knowledge Base name survives a teardown.
* The names the helper removes are the names deploy-kb.sh writes, so the two
  scripts cannot drift into a teardown that leaves the backend pointing at
  deleted Knowledge Bases (#876).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from test_teardown_region_and_summary import _TeardownTestCase

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_KB_SH = PROJECT_ROOT / "scripts" / "infrastructure" / "deploy-kb.sh"


class TeardownKnowledgeBaseIdGuardTests(_TeardownTestCase):
    """The helper removes the deployment's Knowledge Base IDs and nothing else."""

    # Synthetic identifiers only.
    GAMELIFT_ID = "KBGAMELIFT1"
    EKS_ID = "KBEKS00001"
    COST_ID = "KBCOST0001"
    LEGACY_ID = "KBLEGACY02"
    # Lines no Knowledge Base owns: a setting, another helper's entry, and two
    # names that merely end with a name the helper removes.
    UNRELATED = (
        "AWS_REGION=us-west-2",
        "GBAW_GAMELIFT_PROMPT_ARN=arn:aws:bedrock:us-west-2:123456789012:prompt/EXAMPLE",
        "GBAW_LEGACY_GAMELIFT_KB_ID=KBNOTTHIS01",
        "GBAW_LEGACY_KNOWLEDGE_BASE_ID=KBNOTTHIS02",
    )

    def setUp(self) -> None:
        super().setUp()
        self.install_real_kb_helper()
        self.env_file = self.tree / "backend" / ".env.local"

    def write_env_file(self, *lines: str) -> None:
        self.env_file.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

    def env_lines(self) -> list[str]:
        return self.env_file.read_text(encoding="utf-8").splitlines()

    def run_kb_helper(self) -> subprocess.CompletedProcess[str]:
        """Run the helper on its own: one stack deleted, the other two missing."""
        return self.run_teardown(
            region="us-west-2", existing_stacks=("game-agent-kb-cost",), kb_helper_only=True
        )

    def test_a_name_that_only_ends_in_a_knowledge_base_name_is_kept(self) -> None:
        self.write_env_file(
            f"GBAW_GAMELIFT_KB_ID={self.GAMELIFT_ID}",
            f"GBAW_EKS_KB_ID={self.EKS_ID}",
            f"GBAW_COST_KB_ID={self.COST_ID}",
            f"GBAW_KNOWLEDGE_BASE_ID={self.LEGACY_ID}",
            *self.UNRELATED,
        )

        result = self.run_kb_helper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Removed Knowledge Base IDs from", result.stdout)
        # Without the ^ anchor, GBAW_LEGACY_GAMELIFT_KB_ID and
        # GBAW_LEGACY_KNOWLEDGE_BASE_ID would match as substrings and go too.
        self.assertEqual(self.env_lines(), list(self.UNRELATED))
        # The IDs are removed, never echoed.
        for value in (self.GAMELIFT_ID, self.EKS_ID, self.COST_ID, self.LEGACY_ID):
            self.assertNotIn(value, result.stdout)

    def test_the_removed_names_are_the_ones_the_deploy_writes(self) -> None:
        # Whatever deploy-kb.sh appends to .env.local is what a teardown has to
        # remove after deleting the stacks, so the two lists cannot drift apart.
        deploy_text = DEPLOY_KB_SH.read_text(encoding="utf-8")
        written = set(re.findall(r'^echo "(\w+)=\$', deploy_text, re.MULTILINE))
        self.assertEqual(
            written,
            {"GBAW_GAMELIFT_KB_ID", "GBAW_EKS_KB_ID", "GBAW_COST_KB_ID"},
            "deploy-kb.sh writes a different set of Knowledge Base IDs than "
            "teardown-kb.sh knows to remove",
        )

        self.write_env_file(*(f"{name}=KBREMOVEME1" for name in sorted(written)))

        result = self.run_kb_helper()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_lines(), [])
