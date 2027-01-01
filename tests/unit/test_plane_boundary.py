"""Enforces the import boundary between the control plane and the worker."""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"

FORBIDDEN = {
    "control": {"worker", "proxy"},
    "worker": {"control", "proxy"},
    "contracts": {"control", "worker", "proxy"},
    "proxy": {"control", "worker", "contracts"},
}


def imported_planes(source: str, package: str) -> set[str]:
    """Return the airlock subpackages imported by a module located in `package`."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parents = package.split(".")
                parents = parents[: len(parents) - node.level + 1]
                base = ".".join([*parents, base] if base else parents)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return {parts[1] for n in names if (parts := n.split("."))[0] == "airlock" and len(parts) > 1}


@pytest.mark.parametrize("plane", sorted(FORBIDDEN))
def test_plane_does_not_cross_boundary(plane: str) -> None:
    files = sorted((SRC / "airlock" / plane).rglob("*.py"))
    assert files, f"no source files found for {plane}"
    for path in files:
        package = ".".join(path.parent.relative_to(SRC).parts)
        crossed = imported_planes(path.read_text(encoding="utf-8"), package) & FORBIDDEN[plane]
        assert not crossed, f"{path.relative_to(SRC)} must not import {sorted(crossed)}"


@pytest.mark.parametrize(
    "source",
    [
        "import airlock.worker.agent",
        "from airlock import worker",
        "from airlock.worker import agent",
        "from .. import worker",
        "from ..worker import agent",
        "def f():\n    from airlock.worker import agent",
    ],
)
def test_checker_detects_every_import_form(source: str) -> None:
    assert imported_planes(source, "airlock.control") == {"worker"}


def test_checker_allows_shared_contracts() -> None:
    assert imported_planes("from airlock.contracts import run", "airlock.control") == {"contracts"}
