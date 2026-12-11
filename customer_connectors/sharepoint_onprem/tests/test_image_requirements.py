"""requirements.txt (installed by Dockerfile.backend) stays in step with uv.lock.

The backend image installs this file with ``--require-hashes --no-deps`` on top
of the locked environment, so it must pin exactly the plug-in dependencies that
uv.lock does not already provide. A package pinned in both places would be
reinstalled at this file's version, silently undoing a uv.lock bump.
Regenerate with ``make sharepoint-onprem-requirements``.
"""

import re
import tomllib
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PACKAGE_DIR.parents[1]
REQUIREMENTS = PACKAGE_DIR / "requirements.txt"


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_name(spec: str) -> str:
    return _normalize(re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", spec.strip()).group(0))


def _pinned() -> dict[str, list[str]]:
    """Map each pinned package to its requirement lines (continuations joined)."""
    text = REQUIREMENTS.read_text().replace("\\\n", " ")
    entries = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            entries[_requirement_name(line)] = line
    return entries


def _locked() -> set[str]:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    return {_normalize(package["name"]) for package in lock["package"]}


def test_every_pin_is_exact_and_hashed():
    pinned = _pinned()
    assert pinned
    for name, line in pinned.items():
        assert re.search(r"==[^\s;]+", line), f"{name} is not pinned to one version"
        assert "--hash=sha256:" in line, f"{name} has no sha256 hash"


def test_no_package_is_also_owned_by_uv_lock():
    overlap = set(_pinned()) & _locked()
    assert not overlap, (
        f"{sorted(overlap)} now come from uv.lock: run make sharepoint-onprem-requirements"
    )


def test_declared_dependencies_are_locked_or_pinned():
    project = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text())["project"]
    available = set(_pinned()) | _locked()
    missing = {_requirement_name(dep) for dep in project["dependencies"]} - available
    assert not missing, f"{sorted(missing)} unpinned: run make sharepoint-onprem-requirements"
