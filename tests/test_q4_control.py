"""TASK-012 D2 regression tests for the repository-owned q4up/q4down fish functions.

Adapted from the CONTROL-01 external mock harness: the repository function
files in integrations/fish/functions/ are loaded from patched copies whose
single launcher reference points at a stub launcher, with receipts isolated
in a temporary XDG_RUNTIME_DIR. Fish runs with --no-config and an isolated
temporary HOME/XDG_CONFIG_HOME so user fish configuration is never loaded.
Mocks only — the real launcher and runtime are never touched.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

FISH = shutil.which("fish")
REPO_ROOT = Path(__file__).resolve().parents[1]
Q4UP = REPO_ROOT / "integrations/fish/functions/q4up.fish"
Q4DOWN = REPO_ROOT / "integrations/fish/functions/q4down.fish"
LAUNCHER_REF = "~/Work/NeuralEngine/scripts/llm"

STUB_SOURCE = """#!/usr/bin/env python3
import os
import pathlib
import sys

config = pathlib.Path(os.environ["Q4_STUB_DIR"])
with (config / "calls.log").open("a", encoding="utf-8") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
command = sys.argv[1] if len(sys.argv) > 1 else ""
stdout_file = config / f"{command}.stdout"
exit_file = config / f"{command}.exit"
if stdout_file.exists():
    sys.stdout.write(stdout_file.read_text(encoding="utf-8"))
code = 0
if exit_file.exists():
    try:
        code = int(exit_file.read_text(encoding="utf-8").strip())
    except ValueError:
        code = 0
raise SystemExit(code)
"""


def _switch_doc(**overrides: object) -> dict[str, object]:
    doc: dict[str, object] = {
        "api_version": 1,
        "operation": "switch",
        "ownership": "STARTED",
        "profile": "QWEN4",
        "pid": 321,
        "process_start_ticks": 456,
        "endpoint": "http://127.0.0.1:18086/v1",
    }
    doc.update(overrides)
    return doc


def _stop_doc(**overrides: object) -> dict[str, object]:
    doc: dict[str, object] = {
        "api_version": 1,
        "operation": "stop_owned",
        "result": "STOPPED",
        "profile": "QWEN4",
        "pid": 321,
        "process_start_ticks": 456,
    }
    doc.update(overrides)
    return doc


@pytest.fixture()
def q4(tmp_path: Path) -> SimpleNamespace:
    assert FISH is not None, "fish is not installed"
    assert Q4UP.is_file(), f"repository fish function missing: {Q4UP}"
    assert Q4DOWN.is_file(), f"repository fish function missing: {Q4DOWN}"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    fish_home = tmp_path / "fish-home"
    fish_home.mkdir()
    fish_config = tmp_path / "fish-config"
    fish_config.mkdir()
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    stub = stub_dir / "llm-stub"
    stub.write_text(STUB_SOURCE, encoding="utf-8")
    stub.chmod(0o755)
    assert " " not in str(stub)
    patched: dict[str, Path] = {}
    for name, source in (("q4up", Q4UP), ("q4down", Q4DOWN)):
        text = source.read_text(encoding="utf-8")
        assert text.count(LAUNCHER_REF) == 1, f"{source}: expected one launcher reference"
        target = tmp_path / f"{name}.fish"
        target.write_text(text.replace(LAUNCHER_REF, str(stub)), encoding="utf-8")
        patched[name] = target
    return SimpleNamespace(
        tmp_path=tmp_path,
        runtime=runtime,
        fish_home=fish_home,
        fish_config=fish_config,
        stub_dir=stub_dir,
        patched=patched,
    )


def _set_stub(q4: SimpleNamespace, command: str, stdout: str, exit_code: int = 0) -> None:
    (q4.stub_dir / f"{command}.stdout").write_text(stdout, encoding="utf-8")
    (q4.stub_dir / f"{command}.exit").write_text(f"{exit_code}\n", encoding="utf-8")


def _calls(q4: SimpleNamespace) -> str:
    log = q4.stub_dir / "calls.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


def _receipt_path(q4: SimpleNamespace) -> Path:
    return Path(q4.runtime) / "q4-owned.json"


def _write_receipt(q4: SimpleNamespace, doc: dict[str, object]) -> None:
    _receipt_path(q4).write_text(json.dumps(doc), encoding="utf-8")


def _run(q4: SimpleNamespace, function: str) -> subprocess.CompletedProcess[str]:
    script = f"source {q4.patched[function]}; {function}"
    env = {
        **os.environ,
        "HOME": str(q4.fish_home),
        "XDG_CONFIG_HOME": str(q4.fish_config),
        "XDG_RUNTIME_DIR": str(q4.runtime),
        "Q4_STUB_DIR": str(q4.stub_dir),
    }
    return subprocess.run(
        [str(FISH), "--no-config", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_fish_functions_syntax_ok(q4: SimpleNamespace) -> None:
    if FISH is None:
        pytest.skip("fish is not installed")
    for source in (Q4UP, Q4DOWN):
        result = subprocess.run(
            [FISH, "--no-config", "-n", str(source)],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "HOME": str(q4.fish_home),
                "XDG_CONFIG_HOME": str(q4.fish_config),
            },
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def test_q4up_accepts_valid_started_switch(q4: SimpleNamespace) -> None:
    _set_stub(q4, "switch-json", json.dumps(_switch_doc()))
    result = _run(q4, "q4up")
    assert result.returncode == 0, result.stderr
    receipt = json.loads(_receipt_path(q4).read_text(encoding="utf-8"))
    assert receipt["api_version"] == 1
    assert receipt["operation"] == "switch"
    assert receipt["ownership"] == "STARTED"
    assert (receipt["pid"], receipt["process_start_ticks"]) == (321, 456)
    assert "switch-json" in _calls(q4)


@pytest.mark.parametrize(
    "case",
    [
        "missing_api_version",
        "api_version_2",
        "api_version_string",
        "missing_operation",
        "wrong_operation",
    ],
)
def test_q4up_rejects_unsupported_version_or_operation(q4: SimpleNamespace, case: str) -> None:
    doc = _switch_doc()
    if case == "missing_api_version":
        doc.pop("api_version")
    elif case == "api_version_2":
        doc["api_version"] = 2
    elif case == "api_version_string":
        doc["api_version"] = "1"
    elif case == "missing_operation":
        doc.pop("operation")
    elif case == "wrong_operation":
        doc["operation"] = "verify"
    _set_stub(q4, "switch-json", json.dumps(doc))
    result = _run(q4, "q4up")
    assert result.returncode == 1
    assert not _receipt_path(q4).exists()


def test_q4up_rejects_borrowed_and_malformed(q4: SimpleNamespace) -> None:
    _set_stub(q4, "switch-json", json.dumps(_switch_doc(ownership="BORROWED")))
    assert _run(q4, "q4up").returncode == 1
    assert not _receipt_path(q4).exists()
    _set_stub(q4, "switch-json", "not json")
    assert _run(q4, "q4up").returncode == 1
    assert not _receipt_path(q4).exists()


def test_q4down_valid_stop_removes_receipt(q4: SimpleNamespace) -> None:
    _write_receipt(q4, _switch_doc())
    _set_stub(q4, "stop-owned-json", json.dumps(_stop_doc()))
    result = _run(q4, "q4down")
    assert result.returncode == 0, result.stderr
    assert not _receipt_path(q4).exists()
    calls = _calls(q4)
    assert "stop-owned-json" in calls
    assert "--expected-pid 321" in calls
    assert "--expected-start-ticks 456" in calls


@pytest.mark.parametrize(
    "case",
    [
        "missing_api_version",
        "api_version_2",
        "api_version_string",
        "missing_operation",
        "wrong_operation",
        "borrowed_ownership",
    ],
)
def test_q4down_rejects_invalid_receipt_without_calling_launcher(
    q4: SimpleNamespace, case: str
) -> None:
    doc = _switch_doc()
    if case == "missing_api_version":
        doc.pop("api_version")
    elif case == "api_version_2":
        doc["api_version"] = 2
    elif case == "api_version_string":
        doc["api_version"] = "1"
    elif case == "missing_operation":
        doc.pop("operation")
    elif case == "wrong_operation":
        doc["operation"] = "stop_owned"
    elif case == "borrowed_ownership":
        doc["ownership"] = "BORROWED"
    _write_receipt(q4, doc)
    _set_stub(q4, "stop-owned-json", json.dumps(_stop_doc()))
    result = _run(q4, "q4down")
    assert result.returncode == 1
    assert _receipt_path(q4).exists()
    assert "stop-owned-json" not in _calls(q4)


@pytest.mark.parametrize(
    "case",
    [
        "missing_api_version",
        "api_version_2",
        "api_version_string",
        "missing_operation",
        "wrong_operation",
        "not_owned_result",
        "missing_result",
        "pid_mismatch",
    ],
)
def test_q4down_preserves_receipt_on_invalid_stop_response(q4: SimpleNamespace, case: str) -> None:
    doc = _stop_doc()
    if case == "missing_api_version":
        doc.pop("api_version")
    elif case == "api_version_2":
        doc["api_version"] = 2
    elif case == "api_version_string":
        doc["api_version"] = "1"
    elif case == "missing_operation":
        doc.pop("operation")
    elif case == "wrong_operation":
        doc["operation"] = "verify"
    elif case == "not_owned_result":
        doc["result"] = "NOT_OWNED_OR_REPLACED"
    elif case == "missing_result":
        doc.pop("result")
    elif case == "pid_mismatch":
        doc["pid"] = 999
    _write_receipt(q4, _switch_doc())
    _set_stub(q4, "stop-owned-json", json.dumps(doc))
    result = _run(q4, "q4down")
    assert result.returncode == 1
    assert _receipt_path(q4).exists()
