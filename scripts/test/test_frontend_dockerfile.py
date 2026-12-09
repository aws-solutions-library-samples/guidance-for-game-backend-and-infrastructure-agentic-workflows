"""Static invariants for the frontend image's base and runtime stage (#797, #799)."""

# Standard library
import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).parents[2]
DOCKERFILE = PROJECT_ROOT / "ui" / "Dockerfile"


def _stages(text: str) -> dict[str, tuple[str, str]]:
    """Map each stage name to (parent image or stage, stage body)."""
    stages: dict[str, tuple[str, str]] = {}
    matches = list(re.finditer(r"^FROM\s+(\S+)\s+AS\s+(\S+)\s*$", text, re.MULTILINE))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        stages[match.group(2)] = (match.group(1), text[match.end() : end])
    return stages


class FrontendDockerfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stages = _stages(DOCKERFILE.read_text(encoding="utf-8"))

    def test_base_is_amazon_linux_2023_with_security_updates(self) -> None:
        parent, body = self.stages["base"]
        self.assertEqual(parent, "public.ecr.aws/amazonlinux/amazonlinux:2023-minimal")
        self.assertRegex(body, r"microdnf upgrade -y --refresh")
        self.assertRegex(body, r"microdnf install -y [^\n]*\bnodejs24\b")
        self.assertNotIn("nodejs24-npm", body)

    def test_no_stage_uses_an_alpine_or_busybox_base(self) -> None:
        for name, (parent, body) in self.stages.items():
            with self.subTest(stage=name):
                self.assertNotIn("alpine", parent)
                self.assertNotRegex(body, r"\bapk\s")

    def test_runtime_stage_omits_build_tooling_and_runs_unprivileged(self) -> None:
        parent, body = self.stages["runner"]
        self.assertEqual(parent, "base", "the runtime must not inherit npm from build-base")
        self.assertNotIn("nodejs24-npm", body)
        self.assertRegex(body, r"microdnf remove -y shadow-utils")
        users = re.findall(r"^USER\s+(\S+)\s*$", body, re.MULTILINE)
        self.assertEqual(users, ["nextjs"])
        self.assertRegex(body, r"useradd --system --uid 1001\b")

    def test_npm_is_only_installed_for_build_stages(self) -> None:
        for name in ("deps", "builder"):
            with self.subTest(stage=name):
                self.assertEqual(self.stages[name][0], "build-base")
        self.assertIn("nodejs24-npm", self.stages["build-base"][1])


if __name__ == "__main__":
    unittest.main()
