"""Lockfile contracts for backend dependencies with published security advisories.

Dependabot cannot raise a transitive uv dependency in ``backend/uv.lock``, so
these fixes are made with ``uv lock --upgrade-package``. These tests keep each
locked version, and the runtime pin exported to ``backend/requirements.txt``,
at or above the first patched release, so a later re-lock cannot regress them.
They also keep the lock at the format revision those fixes were written with.
"""

from pathlib import Path
import re
import tomllib
import unittest

PROJECT_ROOT = Path(__file__).parents[2]
UV_LOCK = PROJECT_ROOT / "backend" / "uv.lock"
REQUIREMENTS = PROJECT_ROOT / "backend" / "requirements.txt"

# package -> (first patched version, advisories, exported to requirements.txt)
MINIMUM_PATCHED = {
    "aiohttp": ((3, 14, 4), "GHSA-2g87-pp6c-29x5, GHSA-5wr8-gcqf-gqf3", True),
    "multidict": ((6, 9, 1), "GHSA-54p9-h82j-f925", True),
    "certifi": ((2026, 10, 19), "GHSA-6q48-6c7w-9gw2", True),
    "uv": ((0, 13, 4), "GHSA-hq85-5cpj-mr62", False),
    "virtualenv": ((21, 14, 13), "GHSA-vxj4-q4g9-crj7, GHSA-c978-59m8-c77v, GHSA-cx6f-vjhg-g3cc", False),
    "pypdf": (
        (6, 21, 4),
        "GHSA-39mj-jf6j-2qj3, GHSA-7mh2-4gg2-979f, GHSA-9mx8-4j7g-633p, GHSA-qfv9-64jg-mh7p, "
        "GHSA-6c7f-9265-g8fw, GHSA-gmh7-3g9r-mjh5, GHSA-jr96-gvgh-j3r4, GHSA-4vqv-7265-gm2w, "
        "GHSA-5849-834g-hvw5, GHSA-mfr5-77xh-9j7h, GHSA-42gh-23hr-vphw, GHSA-62m5-6wh8-28x7, "
        "GHSA-cggf-277g-3q54, GHSA-x3rh-gjgm-fmqc",
        True,
    ),
    "docutils": ((0, 23, 1), "GHSA-c3cf-rq9c-2hg9", True),
    "black": ((26, 10, 1), "GHSA-cg8m-r9f2-5wm2", False),
    "filelock": ((4, 2, 1), "GHSA-v4x8-3wr5-3wq8", False),
    "fastmcp": ((3, 4, 10), "GHSA-7xgj-8392-5q4r", True),
    "fastmcp-slim": ((3, 4, 10), "GHSA-7xgj-8392-5q4r", True),
    "mcp": ((1, 30, 0), "GHSA-84m7-p3x7-pcfv", True),
    "setuptools": ((84, 1, 0), "GHSA-xmj3-9gf7-h52w", True),
    "authlib": (
        (1, 9, 5),
        "GHSA-6v38-4h7w-rj9h, GHSA-7vr2-2fgp-9w7p, GHSA-8m4g-j4wp-wgcg, GHSA-x4rv-c3wx-4cr8, "
        "GHSA-c5mf-xmp2-59rc, GHSA-fch4-3c6x-j4gc, GHSA-q686-2qmg-hqc7, GHSA-jj7h-c3hg-m23x, "
        "GHSA-f3fg-34g9-v7jx, GHSA-gp2m-377p-m4j3, GHSA-9qr6-8289-9j56, GHSA-f7j6-p4qx-gq99",
        True,
    ),
    "dnspython": ((2, 9, 0), "GHSA-45c3-73f7-pv4m", True),
    "pyasn1": (
        (0, 6, 5),
        "GHSA-9m75-vc3g-4x39, GHSA-mm57-4v3p-rchx, GHSA-2qm8-x737-gmw5, GHSA-fm9c-5rcf-2q5p",
        True,
    ),
    "joserfc": ((1, 7, 6), "GHSA-jpxq-7h8p-2q76, GHSA-9pg5-8c7x-5hfx", True),
    "opentelemetry-api": ((1, 45, 2), "GHSA-xcq7-p3pf-p88h, GHSA-mf5v-w3w3-f6cg", True),
    "opentelemetry-propagator-jaeger": ((1, 45, 0), "GHSA-f5m9-jfrj-jjj7", True),
    "soupsieve": (
        (4, 1),
        "GHSA-mmhr-3c5m-f64f, GHSA-7g44-g9rc-x53w, GHSA-8jvp-3x96-xpqw, GHSA-f3mv-fm3p-593v",
        True,
    ),
}


# package -> (first patched version, advisories). The package may be absent from
# the lock, but any locked copy must be patched. strands-agents-tools caps Pillow
# below 13.0.0, the first release that fixes these, so the backend depends on
# neither strands-agents-tools nor strands-agents-builder.
ABSENT_OR_PATCHED = {
    "pillow": ((13, 0, 0), "GHSA-8g5g-8vmr-9782 and the other Pillow advisories fixed in 13.0.0"),
}

# uv.lock format revision: uv 0.13.4 writes 5, uv 0.10 writes 3. An older uv that re-resolves
# the project (for example after a pyproject.toml change) rewrites the file at its own
# revision without changing any locked version, so the regression is easy to miss in review.
# A current uv leaves a lock that already satisfies pyproject.toml untouched, so restoring
# the revision needs a forced re-resolve: naming the virtual project in --upgrade-package
# keeps every locked version.
MINIMUM_LOCK_REVISION = 5
RELOCK_COMMAND = "cd backend && uvx --from 'uv>=0.13.4' uv lock --upgrade-package game-agent-backend"


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


class BackendLockAdvisoryTests(unittest.TestCase):
    def setUp(self) -> None:
        lock = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
        self.revision: int = lock.get("revision", 0)
        self.locked: dict[str, list[str]] = {}
        for package in lock["package"]:
            self.locked.setdefault(package["name"].lower(), []).append(package["version"])
        self.pins = dict(
            match.groups()
            for match in re.finditer(r"^([A-Za-z0-9_.-]+)==(\S+)", REQUIREMENTS.read_text(encoding="utf-8"), re.M)
        )

    def test_docutils_pin_requires_the_uv_override(self) -> None:
        # awscli declares docutils<=0.19, so the exported pin only installs where uv reads the override.
        pyproject = tomllib.loads((PROJECT_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8"))
        overrides = pyproject.get("tool", {}).get("uv", {}).get("override-dependencies", [])
        pin = self.pins.get("docutils")
        if pin is not None and _version_tuple(pin) > (0, 19):
            docutils_overrides = [item for item in overrides if re.match(r"docutils\s*[<>=!~]", item)]
            self.assertTrue(
                docutils_overrides,
                "requirements.txt pins docutils above 0.19 but backend/pyproject.toml has no "
                "[tool.uv] override-dependencies entry for docutils; awscli's pin would make the export uninstallable",
            )
            for item in docutils_overrides:
                lower = re.search(r">=\s*([0-9.]+)", item)
                self.assertIsNotNone(lower, f"docutils override {item!r} needs a >= lower bound")
                assert lower is not None
                self.assertGreaterEqual(
                    _version_tuple(lower.group(1)),
                    MINIMUM_PATCHED["docutils"][0],
                    f"docutils override {item!r} allows a release older than the first patched version",
                )
                self.assertRegex(item, r"<\s*[0-9]", f"docutils override {item!r} needs an upper bound")

    def test_deploy_scripts_force_direct_code_deploy_for_the_uv_override(self) -> None:
        # Container mode installs requirements.txt without backend/pyproject.toml, so the
        # docutils override would be ignored and the install would fail in CodeBuild.
        scripts = {
            "scripts/deploy.sh": (r"command -v zip\b",),
            "scripts/powershell/Public/Deploy-GameAgent.ps1": (r"Get-Command zip\b",),
        }
        for relative, zip_checks in scripts.items():
            text = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
            configure_calls = re.findall(r"agentcore configure\b(.*?)--non-interactive", text, re.S)
            self.assertTrue(configure_calls, f"{relative}: no agentcore configure call found")
            for call in configure_calls:
                self.assertIn("--deployment-type direct_code_deploy", call, f"{relative}: configure must pin the mode")
            for pattern in zip_checks:
                self.assertRegex(text, pattern, f"{relative}: zip prerequisite check missing")

    def test_lock_keeps_the_current_format_revision(self) -> None:
        self.assertGreaterEqual(
            self.revision,
            MINIMUM_LOCK_REVISION,
            f"uv.lock is at format revision {self.revision}, below {MINIMUM_LOCK_REVISION}: an older uv rewrote it. "
            f"Re-lock with a current uv without upgrading anything: {RELOCK_COMMAND}",
        )

    def test_every_locked_copy_is_at_or_above_the_patched_version(self) -> None:
        for name, (minimum, advisories, _) in MINIMUM_PATCHED.items():
            versions = self.locked.get(name)
            self.assertTrue(versions, f"{name} is no longer in uv.lock; remove it from MINIMUM_PATCHED")
            for version in versions:
                self.assertGreaterEqual(
                    _version_tuple(version),
                    minimum,
                    f"uv.lock resolves {name} to {version}, below the release that fixes {advisories}",
                )

    def test_capped_packages_are_absent_or_patched(self) -> None:
        for name, (minimum, advisories) in ABSENT_OR_PATCHED.items():
            for version in self.locked.get(name, []):
                self.assertGreaterEqual(
                    _version_tuple(version),
                    minimum,
                    f"uv.lock resolves {name} to {version}, below the release that fixes {advisories}",
                )
            if name in self.pins:
                self.assertGreaterEqual(
                    _version_tuple(self.pins[name]),
                    minimum,
                    f"requirements.txt pins {name}=={self.pins[name]}, below the release that fixes {advisories}",
                )

    def test_runtime_requirements_pin_the_patched_version(self) -> None:
        for name, (minimum, advisories, exported) in MINIMUM_PATCHED.items():
            if not exported:
                self.assertNotIn(name, self.pins, f"{name} is a development tool and must not be exported")
                continue
            self.assertIn(name, self.pins, f"requirements.txt no longer pins {name}; regenerate it with uv export")
            self.assertGreaterEqual(
                _version_tuple(self.pins[name]),
                minimum,
                f"requirements.txt pins {name}=={self.pins[name]}, below the release that fixes {advisories}",
            )


if __name__ == "__main__":
    unittest.main()
