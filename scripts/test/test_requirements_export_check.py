"""Exercise the backend-tests check that the committed requirements export matches uv.lock.

``backend/requirements.txt`` is the committed deployment export of
``backend/uv.lock``. Dependabot's uv updater changes only the lock (#817), so the
check must not stop the job at the first drift: later steps test the regenerated
export, and a final step still fails the required job until the export is
committed. Human pull requests that forget to regenerate fail the same way.
"""

# Standard library
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).parents[2]
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "test.yml"
CHECK_STEP = "Check deployment requirements against the lockfile"
REQUIRE_STEP = "Require the committed requirements export to match the lockfile"
REGENERATE = (
    "cd backend && uv export --frozen --format requirements-txt --no-dev --no-hashes --output-file requirements.txt"
)


def _backend_job() -> str:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    return workflow.split("\n  backend-tests:\n", 1)[1].split("\n  frontend-tests:\n", 1)[0]


def _steps(job: str) -> dict[str, str]:
    steps = {}
    for block in job.split("\n    - ")[1:]:
        first = block.splitlines()[0]
        if first.startswith("name: "):
            steps[first[len("name: ") :].strip()] = block
    return steps


def _run_script(step: str) -> str:
    body = step.split("\n      run: |\n", 1)[1]
    return textwrap.dedent(body)


@unittest.skipUnless(shutil.which("bash"), "The workflow steps use Bash")
class RequirementsExportCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.job = _backend_job()
        self.steps = _steps(self.job)

    def _run_check(self, committed: str | None, exported: str, uv_exit: int = 0):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binaries = root / "bin"
            binaries.mkdir()
            backend = root / "backend"
            backend.mkdir()
            scratch = root / "tmp"
            scratch.mkdir()
            if committed is not None:
                (backend / "requirements.txt").write_text(committed, encoding="utf-8")
            (root / "export.txt").write_text(exported, encoding="utf-8")
            uv = binaries / "uv"
            uv.write_text(
                "#!/bin/bash\n"
                'printf "%s\\n" "$*" >> "$CALLS"\n'
                'if [ "$UV_EXIT" != 0 ]; then exit "$UV_EXIT"; fi\n'
                'while [ "$#" -gt 0 ]; do\n'
                '  if [ "$1" = --output-file ]; then cp "$EXPORT" "$2"; fi\n'
                "  shift\n"
                "done\n",
                encoding="utf-8",
            )
            uv.chmod(0o755)
            output = root / "github-output"
            output.touch()
            script = _run_script(self.steps[CHECK_STEP]).replace("/tmp/", f"{scratch}/")
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                cwd=backend,
                env={
                    **os.environ,
                    "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                    "CALLS": str(root / "calls.log"),
                    "EXPORT": str(root / "export.txt"),
                    "UV_EXIT": str(uv_exit),
                    "GITHUB_OUTPUT": str(output),
                },
                capture_output=True,
                text=True,
            )
            requirements = backend / "requirements.txt"
            final = requirements.read_text(encoding="utf-8") if requirements.exists() else None
            calls = (root / "calls.log").read_text(encoding="utf-8").splitlines()
            return result, output.read_text(encoding="utf-8"), final, calls

    def test_matching_export_passes_without_rewriting_the_committed_file(self):
        committed = "# header written by one uv version\nboto3==1.0.0\n"
        exported = "# a different header\n\nboto3==1.0.0\n"
        result, output, final, calls = self._run_check(committed, exported)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.strip(), "drift=false")
        self.assertEqual(final, committed)
        self.assertEqual(1, len(calls), calls)
        self.assertTrue(
            calls[0].startswith("export --frozen --format requirements-txt --no-dev --no-hashes --output-file "),
            calls[0],
        )
        self.assertTrue(calls[0].endswith("/backend-requirements.txt"), calls[0])

    def test_drift_is_recorded_and_later_steps_see_the_regenerated_export(self):
        result, output, final, _ = self._run_check("pypdf==6.21.4\n", "pypdf==7.2.0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.strip(), "drift=true")
        self.assertEqual(final, "pypdf==7.2.0\n")
        self.assertIn("-pypdf==6.21.4", result.stdout)
        self.assertIn("+pypdf==7.2.0", result.stdout)
        self.assertIn("::warning file=backend/requirements.txt::", result.stdout)

    def test_missing_committed_export_counts_as_drift(self):
        result, output, final, _ = self._run_check(None, "boto3==1.0.0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.strip(), "drift=true")
        self.assertEqual(final, "boto3==1.0.0\n")

    def test_export_failure_fails_the_step(self):
        result, output, final, _ = self._run_check("boto3==1.0.0\n", "", uv_exit=2)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(output, "")
        self.assertEqual(final, "boto3==1.0.0\n")

    def test_drift_still_fails_the_job_in_its_last_step(self):
        names = list(self.steps)
        self.assertEqual(names[-1], REQUIRE_STEP)
        self.assertLess(names.index(CHECK_STEP), names.index("Run repository script tests"))
        require = self.steps[REQUIRE_STEP]
        self.assertIn("id: requirements", self.steps[CHECK_STEP])
        self.assertIn("if: ${{ !cancelled() && steps.requirements.outputs.drift == 'true' }}", require)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "backend-requirements.diff").write_text("-pypdf==6.21.4\n+pypdf==7.2.0\n", encoding="utf-8")
            summary = root / "summary.md"
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", _run_script(require).replace("/tmp/", f"{root}/")],
                cwd=root,
                env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("::error file=backend/requirements.txt::", result.stdout)
            self.assertIn(REGENERATE, result.stdout)
            text = summary.read_text(encoding="utf-8")
            self.assertIn(REGENERATE, text)
            self.assertIn("+pypdf==7.2.0", text)

    def test_regeneration_command_matches_the_check_export(self):
        check = _run_script(self.steps[CHECK_STEP])
        export = check.split("uv export ", 1)[1].split(" > /dev/null", 1)[0].replace("\\\n", " ")
        flags = " ".join(export.split()).replace("/tmp/backend-requirements.txt", "requirements.txt")
        self.assertEqual("cd backend && uv export " + flags, REGENERATE)


if __name__ == "__main__":
    unittest.main()
