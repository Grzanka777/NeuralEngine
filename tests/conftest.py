"""Inject an isolated provisioned anchor in the test interpreter and children."""

import os
from pathlib import Path

import pytest

from neural_engine.infrastructure import local_brain_write_scope


@pytest.fixture(autouse=True)
def isolated_brain_anchor(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    directory = tmp_path_factory.mktemp("brain-admission")
    anchor = directory / f"{os.geteuid()}.lock"
    anchor.touch(mode=0o600)
    monkeypatch.setattr(local_brain_write_scope, "_production_anchor", lambda: anchor)

    (directory / "sitecustomize.py").write_text(
        """from importlib.machinery import PathFinder, SourceFileLoader
from pathlib import Path
import sys

class TestScopeLoader(SourceFileLoader):
    def exec_module(self, module):
        super().exec_module(module)
        module._production_anchor = lambda: Path(ANCHOR)

class TestScopeFinder:
    def find_spec(self, fullname, path=None, target=None):
        if fullname != "neural_engine.infrastructure.local_brain_write_scope":
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is not None:
            spec.loader = TestScopeLoader(fullname, spec.origin)
        return spec

sys.meta_path.insert(0, TestScopeFinder())
"""
        + f"ANCHOR = {str(anchor)!r}\n"
    )
    old = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", str(directory) if not old else f"{directory}{os.pathsep}{old}")
    return anchor
