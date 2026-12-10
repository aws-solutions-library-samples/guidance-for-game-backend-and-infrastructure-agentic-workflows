"""Checks that the live KB retrieval tests target the deployed Region.

backend/tests/integration/test_multi_kb_integration.py's TestKBRetrievalQuality
asserts on documents retrieved from the three per-domain Knowledge Bases. A
Knowledge Base exists only in the Region it was deployed to, so a literal
Region in those tests fails every assertion wherever that literal is not the
deployment Region (issue #845).

- The module binds every retrieve tool to ``config.settings.AWS_REGION``, the
  same Region the specialists pass.
- No Region literal is left in the module, so a new test cannot reintroduce
  one.

These are static checks; nothing here imports the backend or calls AWS.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MODULE = REPOSITORY_ROOT / "backend" / "tests" / "integration" / "test_multi_kb_integration.py"
SPECIALIST = REPOSITORY_ROOT / "backend" / "src" / "agents" / "base_specialist.py"

# An AWS Region code: us-west-2, eu-central-1, ap-southeast-1, us-gov-west-1.
REGION_LITERAL = re.compile(r"\b[a-z]{2}(?:-gov)?(?:-[a-z]+)+-\d\b")

FACTORY = "create_kb_retrieve_tool"


def _factory_calls(tree: ast.Module) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(FACTORY)]


def _region_argument(call: ast.Call) -> str:
    """Return the Region argument as source text, or "" when none is given.

    An omitted Region is as wrong as a literal one: the factory's own default
    is a literal Region.
    """
    for keyword in call.keywords:
        if keyword.arg == "region":
            return ast.unparse(keyword.value)
    if len(call.args) > 1:
        return ast.unparse(call.args[1])
    return ""


class KbRetrievalRegionGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = MODULE.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)

    def test_module_imports_the_configured_region(self) -> None:
        # assertTrue, not assertIn: a failing assertIn would print the whole module.
        self.assertTrue(
            "from config.settings import AWS_REGION" in self.source,
            f"{MODULE.name} must import AWS_REGION from config.settings",
        )

    def test_every_retrieve_tool_binds_the_configured_region(self) -> None:
        calls = _factory_calls(self.tree)
        self.assertTrue(calls, f"expected {FACTORY} calls in {MODULE.name}")
        for call in calls:
            self.assertEqual(
                _region_argument(call),
                "AWS_REGION",
                f"line {call.lineno}: bind the Region to AWS_REGION, not a literal",
            )

    def test_no_region_literal_is_left_in_the_module(self) -> None:
        found = sorted({match.group(0) for match in REGION_LITERAL.finditer(self.source)})
        self.assertEqual(found, [], f"{MODULE.name} must not name a Region: {found}")

    def test_the_specialists_pass_the_same_region(self) -> None:
        specialist = SPECIALIST.read_text(encoding="utf-8")
        calls = _factory_calls(ast.parse(specialist))
        self.assertTrue(calls, f"expected {FACTORY} calls in {SPECIALIST.name}")
        for call in calls:
            self.assertIn("AWS_REGION", ast.unparse(call))
        self.assertTrue(
            "from config.settings import" in specialist,
            f"{SPECIALIST.name} must take its Region from config.settings",
        )


if __name__ == "__main__":
    unittest.main()
