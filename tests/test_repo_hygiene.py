"""Repository-level hygiene: no stray build artifacts and required project files present."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_SUFFIXES = (".whl", ".bundle", ".zip", ".tar.gz", ".pyc")


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return out.stdout.splitlines()


def test_no_build_artifacts_are_tracked():
    bad = [f for f in tracked_files() if f.endswith(FORBIDDEN_SUFFIXES)]
    assert not bad, f"build artifacts must not be committed: {bad}"


def test_project_files_present():
    for name in ("LICENSE", "README.md", "CITATION.cff", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"):
        assert (ROOT / name).is_file(), f"missing {name}"
