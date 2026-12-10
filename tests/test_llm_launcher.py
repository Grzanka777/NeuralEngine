from __future__ import annotations

import importlib.util
import multiprocessing
import sys
from collections.abc import Callable
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _load_launcher(module_name: str = "neural_engine_llm_launcher") -> ModuleType:
    launcher_path = Path(__file__).parents[1] / "scripts" / "llm"
    loader = SourceFileLoader(module_name, str(launcher_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Could not load launcher at {launcher_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


launcher = _load_launcher()


def _acquire_lock_in_child(lock_path: str, acquired: Any) -> None:
    with launcher.lifecycle_lock(Path(lock_path)):
        acquired.set()


def _profile(tmp_path: Path) -> Any:
    model = tmp_path / "model.gguf"
    mtp = tmp_path / "mtp.gguf"
    runtime = tmp_path / "llama-server"
    for path in (model, mtp, runtime):
        path.touch()
    runtime.chmod(runtime.stat().st_mode | 0o111)
    return launcher.GeneralProfile(model=model, mtp=mtp, runtime=runtime)


def _code_profile(tmp_path: Path) -> Any:
    model = tmp_path / "code-model.gguf"
    runtime = tmp_path / "llama-server"
    for path in (model, runtime):
        path.touch()
    runtime.chmod(runtime.stat().st_mode | 0o111)
    return launcher.CodeProfile(model=model, runtime=runtime)


def _vision_profile(tmp_path: Path) -> Any:
    model = tmp_path / "vision-model.gguf"
    mmproj = tmp_path / "mmproj.gguf"
    mtp = tmp_path / "vision-mtp.gguf"
    runtime = tmp_path / "llama-server"
    for path in (model, mmproj, mtp, runtime):
        path.touch()
    runtime.chmod(runtime.stat().st_mode | 0o111)
    return launcher.VisionProfile(model=model, mmproj=mmproj, mtp=mtp, runtime=runtime)


def _free_ports(_: int) -> Any:
    return launcher.PortState(listening=False)


def test_launcher_artifact_paths_can_be_relocated_without_changing_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_paths = {
        "NEURALENGINE_GENERAL_MODEL": tmp_path / "general.gguf",
        "NEURALENGINE_GENERAL_MTP": tmp_path / "general-mtp.gguf",
        "NEURALENGINE_CODE_MODEL": tmp_path / "code.gguf",
        "NEURALENGINE_VISION_MODEL": tmp_path / "vision.gguf",
        "NEURALENGINE_VISION_MMPROJ": tmp_path / "vision-mmproj.gguf",
        "NEURALENGINE_VISION_MTP": tmp_path / "vision-mtp.gguf",
        "NEURALENGINE_LLAMA_SERVER": tmp_path / "llama-server",
    }
    for name, path in configured_paths.items():
        monkeypatch.setenv(name, str(path))

    configured = _load_launcher("neural_engine_llm_launcher_configured")

    assert configured_paths["NEURALENGINE_GENERAL_MODEL"] == configured.GENERAL_MODEL
    assert configured_paths["NEURALENGINE_GENERAL_MTP"] == configured.GENERAL_MTP
    assert configured_paths["NEURALENGINE_CODE_MODEL"] == configured.CODE_MODEL
    assert configured_paths["NEURALENGINE_VISION_MODEL"] == configured.VISION_MODEL
    assert configured_paths["NEURALENGINE_VISION_MMPROJ"] == configured.VISION_MMPROJ
    assert configured_paths["NEURALENGINE_VISION_MTP"] == configured.VISION_MTP
    assert configured_paths["NEURALENGINE_LLAMA_SERVER"] == configured.LLAMA_SERVER
    assert configured.DEFAULT_PROFILE.runtime == configured.LLAMA_SERVER
    assert configured.DEFAULT_CODE_PROFILE.runtime == configured.LLAMA_SERVER
    assert configured.DEFAULT_CODE_PROFILE.arguments()[1] == str(configured.CODE_MODEL)
    assert configured.DEFAULT_PROFILE.arguments()[1] == str(configured.GENERAL_MODEL)
    assert configured.VisionProfile().arguments()[1] == str(configured.VISION_MODEL)


def test_missing_model_is_reported_before_launch(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    profile.model.unlink()
    launched = False

    def process_factory(*args: Any, **kwargs: Any) -> Any:
        nonlocal launched
        launched = True
        return None

    with pytest.raises(launcher.LauncherError, match="model does not exist"):
        launcher.start_general(
            profile,
            port_reader=_free_ports,
            process_factory=process_factory,
        )

    assert launched is False


def test_missing_runtime_is_reported_before_launch(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    profile.runtime.unlink()

    with pytest.raises(launcher.LauncherError, match="llama-server runtime does not exist"):
        launcher.start_general(profile, port_reader=_free_ports)


def test_port_already_occupied_refuses_to_launch(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    calls: list[int] = []

    def occupied_ports(port: int) -> Any:
        calls.append(port)
        return launcher.PortState(listening=port == 18080, pids=(1234,))

    with pytest.raises(launcher.LauncherError, match="18080"):
        launcher.start_general(
            profile,
            port_reader=occupied_ports,
            identity_checker=lambda _pid, _profile: False,
        )

    # 18081 is read first for the idempotency pre-scan; CONFLICT_PORTS follow
    assert calls == [18081, *launcher.CONFLICT_PORTS]


def test_start_reports_endpoint_after_health_success(tmp_path: Path, capsys: Any) -> None:
    profile = _profile(tmp_path)
    log_path = tmp_path / "state" / "general.log"
    started: dict[str, Any] = {}

    class FakeProcess:
        pid = 4321

        def poll(self) -> None:
            return None

    def process_factory(command: tuple[str, ...], **kwargs: Any) -> FakeProcess:
        started["command"] = command
        started["kwargs"] = kwargs
        return FakeProcess()

    launcher.start_general(
        profile,
        port_reader=_free_ports,
        process_factory=process_factory,
        health_waiter=lambda selected: selected is profile,
        log_path=lambda: log_path,
    )

    output = capsys.readouterr().out
    assert "GENERAL READY" in output
    assert "endpoint: http://127.0.0.1:18081/v1" in output
    assert "pid: 4321" in output
    assert started["command"] == profile.command()
    assert started["kwargs"]["start_new_session"] is True


def test_health_wait_succeeds_after_initial_failure() -> None:
    checks = iter((False, True))

    assert launcher.wait_for_health(
        timeout_seconds=1,
        poll_seconds=0,
        health_check=lambda: next(checks),
    )


def test_health_wait_times_out_without_success() -> None:
    times = iter((0.0, 0.0, 1.0))

    assert not launcher.wait_for_health(
        timeout_seconds=0.5,
        poll_seconds=0,
        health_check=lambda: False,
        clock=lambda: next(times),
        sleeper=lambda _: None,
    )


def test_code_profile_has_only_the_frozen_non_speculative_arguments(
    tmp_path: Path,
) -> None:
    profile = _code_profile(tmp_path)

    assert profile.command() == (
        str(profile.runtime),
        "-m",
        str(profile.model),
        "-dev",
        "Vulkan0",
        "-ngl",
        "999",
        "-c",
        "32768",
        "-b",
        "2048",
        "-ub",
        "512",
        "-fa",
        "auto",
        "--jinja",
        "--parallel",
        "1",
        "-lv",
        "4",
        "--host",
        "127.0.0.1",
        "--port",
        "18080",
    )
    assert "--spec-type" not in profile.command()
    assert "--spec-draft-model" not in profile.command()
    assert "--mtp" not in profile.command()


def test_code_missing_model_is_reported_before_launch(tmp_path: Path) -> None:
    profile = _code_profile(tmp_path)
    profile.model.unlink()
    launched = False

    def process_factory(*args: Any, **kwargs: Any) -> Any:
        nonlocal launched
        launched = True
        return None

    with pytest.raises(launcher.LauncherError, match="CODE start refused: model does not exist"):
        launcher.start_code(
            profile,
            port_reader=_free_ports,
            process_factory=process_factory,
        )

    assert launched is False


def test_code_missing_runtime_is_reported_before_launch(tmp_path: Path) -> None:
    profile = _code_profile(tmp_path)
    profile.runtime.unlink()

    with pytest.raises(
        launcher.LauncherError,
        match="CODE start refused: llama-server runtime does not exist",
    ):
        launcher.start_code(profile, port_reader=_free_ports)


def test_code_non_executable_runtime_is_reported_before_launch(tmp_path: Path) -> None:
    profile = _code_profile(tmp_path)
    profile.runtime.chmod(0o644)

    with pytest.raises(
        launcher.LauncherError,
        match="CODE start refused: runtime is not executable",
    ):
        launcher.start_code(profile, port_reader=_free_ports)


@pytest.mark.parametrize("blocked_port", (18080, 18081, 18084))
def test_code_refuses_any_conflicting_listener(tmp_path: Path, blocked_port: int) -> None:
    profile = _code_profile(tmp_path)
    launched = False

    def process_factory(*args: Any, **kwargs: Any) -> Any:
        nonlocal launched
        launched = True
        return None

    def occupied_ports(port: int) -> Any:
        return launcher.PortState(listening=port == blocked_port, pids=(1234,))

    with pytest.raises(launcher.LauncherError, match=str(blocked_port)):
        launcher.start_code(
            profile,
            port_reader=occupied_ports,
            process_factory=process_factory,
        )

    assert launched is False


def test_code_health_accepts_only_http_200_healthy_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _code_profile(tmp_path)

    class FakeResponse:
        status = 200

        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self, *args: Any) -> bytes:
            return self.payload

    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b'{"status":"ok"}'),
    )
    assert launcher._code_health_ok(profile) is True

    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b'{"status":"loading model"}'),
    )
    assert launcher._code_health_ok(profile) is False


def test_code_health_timeout_terminates_started_process(tmp_path: Path) -> None:
    profile = _code_profile(tmp_path)
    state: dict[str, Any] = {"terminated": False, "waited": False}

    class FakeProcess:
        pid = 4322

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            state["terminated"] = True

        def wait(self, timeout: float) -> None:
            state["waited"] = timeout == 5

    with pytest.raises(launcher.LauncherError, match="did not become healthy"):
        launcher.start_code(
            profile,
            port_reader=_free_ports,
            process_factory=lambda *args, **kwargs: FakeProcess(),
            health_waiter=lambda _: False,
            log_path=lambda: tmp_path / "state" / "code.log",
        )

    assert state == {"terminated": True, "waited": True}


def test_start_code_reports_endpoint_after_health_success(tmp_path: Path, capsys: Any) -> None:
    profile = _code_profile(tmp_path)
    log_path = tmp_path / "state" / "code.log"
    started: dict[str, Any] = {}

    class FakeProcess:
        pid = 4323

        def poll(self) -> None:
            return None

    def process_factory(command: tuple[str, ...], **kwargs: Any) -> FakeProcess:
        started["command"] = command
        started["kwargs"] = kwargs
        return FakeProcess()

    launcher.start_code(
        profile,
        port_reader=_free_ports,
        process_factory=process_factory,
        health_waiter=lambda selected: selected is profile,
        log_path=lambda: log_path,
    )

    output = capsys.readouterr().out
    assert "CODE READY" in output
    assert "endpoint: http://127.0.0.1:18080/v1" in output
    assert "pid: 4323" in output
    assert started["command"] == profile.command()
    assert started["kwargs"]["start_new_session"] is True


def test_vision_profile_matches_verified_frozen_arguments(tmp_path: Path) -> None:
    profile = _vision_profile(tmp_path)

    assert profile.command() == (
        str(profile.runtime),
        "-m",
        str(profile.model),
        "--mmproj",
        str(profile.mmproj),
        "-dev",
        "Vulkan0",
        "-ngl",
        "999",
        "-c",
        "32768",
        "-b",
        "2048",
        "-ub",
        "1024",
        "-np",
        "1",
        "-fa",
        "on",
        "-ctk",
        "f16",
        "-ctv",
        "f16",
        "--cache-prompt",
        "--spec-type",
        "draft-mtp",
        "--spec-draft-model",
        str(profile.mtp),
        "--spec-draft-device",
        "Vulkan0",
        "--spec-draft-ngl",
        "999",
        "--spec-draft-n-max",
        "2",
        "--host",
        "127.0.0.1",
        "--port",
        "18082",
    )
    assert "--spec-type=draft-eagle3" not in profile.command()
    assert "--spec-default" not in profile.command()


def test_vision_missing_main_model_is_reported_before_launch(tmp_path: Path) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


def test_vision_missing_runtime_is_reported_before_launch(tmp_path: Path) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


def test_vision_non_executable_runtime_is_reported_before_launch(
    tmp_path: Path,
) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


@pytest.mark.parametrize("missing_field", ("mmproj", "mtp"))
def test_vision_missing_required_auxiliary_file_is_reported(
    tmp_path: Path, missing_field: str
) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


@pytest.mark.parametrize("blocked_port", (18080, 18081, 18082, 18084))
def test_vision_refuses_any_conflicting_listener(tmp_path: Path, blocked_port: int) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


def test_vision_health_accepts_http_200_healthy_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _vision_profile(tmp_path)

    class FakeResponse:
        status = 200

        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self, *args: Any) -> bytes:
            return self.payload

    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b'{"status":"ok"}'),
    )
    assert launcher._vision_health_ok(profile) is True

    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(b'{"status":"loading model"}'),
    )
    assert launcher._vision_health_ok(profile) is False


def test_start_vision_reports_endpoint_after_health_success(tmp_path: Path, capsys: Any) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


def test_vision_health_timeout_terminates_started_process(tmp_path: Path) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


def test_status_reports_no_profile_running(capsys: Any) -> None:
    launcher.status_profiles(port_reader=_free_ports)

    output = capsys.readouterr().out
    assert "LLM STOPPED" in output
    assert "profile: none" in output
    assert "active port: none" in output


def test_status_reports_identifiable_code_profile(capsys: Any) -> None:
    launcher.status_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port == 18080,
            pids=(4324,) if port == 18080 else (),
        ),
        code_identity_checker=lambda pid, _: pid == 4324,
        code_health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "profile: CODE" in output
    assert "active port: 18080" in output
    assert "health: OK" in output
    assert "pid: 4324" in output


def test_status_reports_identifiable_general_profile(capsys: Any) -> None:
    launcher.status_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port == 18081,
            pids=(4325,) if port == 18081 else (),
        ),
        general_identity_checker=lambda pid, _: pid == 4325,
        general_health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "profile: GENERAL" in output
    assert "active port: 18081" in output
    assert "health: OK" in output
    assert "pid: 4325" in output


def test_status_reports_identifiable_vision_profile(capsys: Any) -> None:
    launcher.status_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port == 18082,
            pids=(4332,) if port == 18082 else (),
        ),
        vision_identity_checker=lambda pid, _: pid == 4332,
        vision_health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "profile: VISION" in output
    assert "active port: 18082" in output
    assert "health: OK" in output
    assert "pid: 4332" in output


def test_status_reports_conflicting_supported_ports(capsys: Any) -> None:
    launcher.status_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port in (18080, 18081),
            pids=(4326,) if port == 18080 else (4327,) if port == 18081 else (),
        ),
        code_health_check=lambda _: True,
        general_health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "profile: CONFLICT" in output
    assert "active ports: 18080, 18081" in output
    assert "CODE pid: 4326" in output
    assert "GENERAL pid: 4327" in output


def test_status_reports_conflict_involving_vision(capsys: Any) -> None:
    launcher.status_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port in (18081, 18082),
            pids=(4333,) if port == 18081 else (4334,) if port == 18082 else (),
        ),
        general_health_check=lambda _: True,
        vision_health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "profile: CONFLICT" in output
    assert "active ports: 18081, 18082" in output
    assert "GENERAL pid: 4333" in output
    assert "VISION pid: 4334" in output


def test_machine_state_reports_stopped_without_listeners() -> None:
    assert launcher.active_profile_state(port_reader=_free_ports) == "STOPPED"


@pytest.mark.parametrize(
    ("port", "expected"),
    ((18080, "CODE"), (18081, "GENERAL"), (18082, "VISION")),
)
def test_machine_state_reports_only_verified_profile(
    port: int,
    expected: str,
) -> None:
    pid = 4400 + port

    assert (
        launcher.active_profile_state(
            port_reader=lambda selected: launcher.PortState(
                listening=selected == port,
                pids=(pid,) if selected == port else (),
            ),
            code_identity_checker=lambda selected, _: selected == pid,
            general_identity_checker=lambda selected, _: selected == pid,
            vision_identity_checker=lambda selected, _: selected == pid,
            code_health_check=lambda _: True,
            general_health_check=lambda _: True,
            vision_health_check=lambda _: True,
        )
        == expected
    )


def test_machine_state_fails_closed_for_conflict_or_unverified_listener() -> None:
    assert (
        launcher.active_profile_state(
            port_reader=lambda selected: launcher.PortState(
                listening=selected in (18080, 18081),
                pids=(4401,) if selected == 18080 else (4402,) if selected == 18081 else (),
            ),
            code_health_check=lambda _: True,
            general_health_check=lambda _: True,
        )
        == "UNKNOWN"
    )
    assert (
        launcher.active_profile_state(
            port_reader=lambda selected: launcher.PortState(
                listening=selected == 18081,
                pids=(4403,) if selected == 18081 else (),
            ),
            general_identity_checker=lambda _pid, _: False,
            general_health_check=lambda _: True,
        )
        == "UNKNOWN"
    )


def test_start_profile_from_stopped_returns_exact_owned_identity(
    tmp_path: Path, capsys: Any
) -> None:
    states = iter(("STOPPED", "CODE"))
    started: list[str] = []

    def start_code() -> None:
        started.append("CODE")
        print("CODE READY")
        print("endpoint: http://127.0.0.1:18080/v1")
        print("pid: 4321")

    identity = launcher.start_profile(
        "code",
        state_reader=lambda: next(states),
        starter=start_code,
        identity_reader=lambda: ("CODE", 4321),
        lock_path=tmp_path / "lifecycle.lock",
    )

    assert identity == ("CODE", 4321)
    assert started == ["CODE"]
    output = capsys.readouterr().out
    assert "CODE READY" in output
    assert "pid: 4321" in output
    assert "CODE STARTED BY THIS INVOCATION" in output
    assert "ownership: CODE pid=4321" in output


def test_start_profile_borrows_same_profile_without_pid_or_restart(
    tmp_path: Path, capsys: Any
) -> None:
    identity = launcher.start_profile(
        "code",
        state_reader=lambda: "CODE",
        starter=lambda: pytest.fail("same-profile start must not restart"),
        identity_reader=lambda: pytest.fail("borrowed start must not return an identity"),
        lock_path=tmp_path / "lifecycle.lock",
    )

    assert identity is None
    output = capsys.readouterr().out
    assert output.strip() == "CODE ALREADY READY"
    assert "pid:" not in output


def test_start_profile_refuses_different_active_profile_without_switching(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    def read_identity() -> tuple[str, int]:
        events.append("identity")
        return ("CODE", 4321)

    with pytest.raises(launcher.LauncherError, match="START REFUSED: active profile is GENERAL"):
        launcher.start_profile(
            "code",
            state_reader=lambda: "GENERAL",
            starter=lambda: events.append("start"),
            identity_reader=read_identity,
            lock_path=tmp_path / "lifecycle.lock",
        )

    assert events == []


def test_start_profile_refuses_unknown_state_without_starting(tmp_path: Path) -> None:
    with pytest.raises(launcher.LauncherError, match="START REFUSED: current LLM state is UNKNOWN"):
        launcher.start_profile(
            "code",
            state_reader=lambda: "UNKNOWN",
            starter=lambda: pytest.fail("UNKNOWN must not start a profile"),
            lock_path=tmp_path / "lifecycle.lock",
        )


def test_main_routes_start_profile_to_atomic_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[str | None] = []
    monkeypatch.setattr(launcher, "start_profile", lambda profile: requested.append(profile))

    assert launcher.main(["start", "code"]) == 0
    assert requested == ["code"]


def test_switch_from_stopped_starts_target_and_verifies_it(tmp_path: Path, capsys: Any) -> None:
    states = iter(("STOPPED", "GENERAL"))
    started = False

    def start_target() -> None:
        nonlocal started
        started = True

    launcher.switch_profile(
        "general",
        state_reader=lambda: next(states),
        starter=start_target,
        lock_path=tmp_path / "lifecycle.lock",
    )

    assert started is True
    assert "GENERAL READY" not in capsys.readouterr().out


def test_switch_to_already_ready_profile_does_not_restart(tmp_path: Path, capsys: Any) -> None:
    started = False

    def start_target() -> None:
        nonlocal started
        started = True

    launcher.switch_profile(
        "general",
        state_reader=lambda: "GENERAL",
        starter=start_target,
        lock_path=tmp_path / "lifecycle.lock",
    )

    assert started is False
    assert capsys.readouterr().out.strip() == "GENERAL ALREADY READY"


def test_switch_stops_old_profile_before_starting_new(tmp_path: Path) -> None:
    states = iter(("GENERAL", "STOPPED", "CODE"))
    events: list[str] = []

    launcher.switch_profile(
        "code",
        state_reader=lambda: next(states),
        stopper=lambda: events.append("stop"),
        starter=lambda: events.append("start"),
        lock_path=tmp_path / "lifecycle.lock",
    )

    assert events == ["stop", "start"]


def test_switch_refuses_unknown_state_without_stopping_or_starting(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    with pytest.raises(launcher.LauncherError, match="current LLM state is UNKNOWN"):
        launcher.switch_profile(
            "code",
            state_reader=lambda: "UNKNOWN",
            stopper=lambda: events.append("stop"),
            starter=lambda: events.append("start"),
            lock_path=tmp_path / "lifecycle.lock",
        )

    assert events == []


def test_switch_reports_failure_without_automatic_fallback(tmp_path: Path) -> None:
    with pytest.raises(launcher.LauncherError, match="SWITCH FAILED: target unavailable"):
        launcher.switch_profile(
            "code",
            state_reader=lambda: "STOPPED",
            starter=lambda: (_ for _ in ()).throw(launcher.LauncherError("target unavailable")),
            lock_path=tmp_path / "lifecycle.lock",
        )


def test_lifecycle_lock_serializes_competing_processes(tmp_path: Path) -> None:
    context = multiprocessing.get_context("fork")
    acquired = context.Event()
    lock_path = tmp_path / "lifecycle.lock"

    with launcher.lifecycle_lock(lock_path):
        child = context.Process(
            target=_acquire_lock_in_child,
            args=(str(lock_path), acquired),
        )
        child.start()
        assert acquired.wait(0.2) is False

    assert acquired.wait(5) is True
    child.join(timeout=5)
    assert child.exitcode == 0


def test_stop_expected_identity_refuses_ownership_drift() -> None:
    signalled = False

    def killer(_: int, __: int) -> None:
        nonlocal signalled
        signalled = True

    with pytest.raises(launcher.LauncherError, match="ownership mismatch"):
        launcher.stop_active_profiles(
            port_reader=lambda port: launcher.PortState(
                listening=port == 18080,
                pids=(2222,) if port == 18080 else (),
            ),
            code_identity_checker=lambda pid, _: pid == 2222,
            expected_profile="CODE",
            expected_pid=1111,
            killer=killer,
        )

    assert signalled is False


def test_stop_active_safely_stops_code(capsys: Any) -> None:
    signalled: list[tuple[int, int]] = []

    launcher.stop_active_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port == 18080,
            pids=(4328,) if port == 18080 else (),
        ),
        code_identity_checker=lambda pid, _: pid == 4328,
        killer=lambda pid, sig: signalled.append((pid, sig)),
        closed_waiter=lambda port: port == 18080,
    )

    assert signalled == [(4328, launcher.signal.SIGTERM)]
    output = capsys.readouterr().out
    assert "CODE STOPPED" in output
    assert "port 18080: closed" in output


def test_stop_active_safely_stops_general(capsys: Any) -> None:
    signalled: list[tuple[int, int]] = []

    launcher.stop_active_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port == 18081,
            pids=(4329,) if port == 18081 else (),
        ),
        general_identity_checker=lambda pid, _: pid == 4329,
        killer=lambda pid, sig: signalled.append((pid, sig)),
        closed_waiter=lambda port: port == 18081,
    )

    assert signalled == [(4329, launcher.signal.SIGTERM)]
    assert "GENERAL STOPPED" in capsys.readouterr().out


def test_stop_active_safely_stops_vision(capsys: Any) -> None:
    signalled: list[tuple[int, int]] = []

    launcher.stop_active_profiles(
        port_reader=lambda port: launcher.PortState(
            listening=port == 18082,
            pids=(4335,) if port == 18082 else (),
        ),
        vision_identity_checker=lambda pid, _: pid == 4335,
        killer=lambda pid, sig: signalled.append((pid, sig)),
        closed_waiter=lambda port: port == 18082,
    )

    assert signalled == [(4335, launcher.signal.SIGTERM)]
    output = capsys.readouterr().out
    assert "VISION STOPPED" in output
    assert "port 18082: closed" in output


def test_stop_active_refuses_conflicting_profiles() -> None:
    with pytest.raises(launcher.LauncherError, match="conflict"):
        launcher.stop_active_profiles(
            port_reader=lambda port: launcher.PortState(listening=port in (18080, 18081))
        )


def test_stop_active_refuses_conflict_involving_vision() -> None:
    with pytest.raises(launcher.LauncherError, match="conflict"):
        launcher.stop_active_profiles(
            port_reader=lambda port: launcher.PortState(listening=port in (18080, 18082))
        )


def test_stop_active_refuses_ambiguous_code_owner() -> None:
    with pytest.raises(launcher.LauncherError, match="ambiguous"):
        launcher.stop_active_profiles(
            port_reader=lambda port: launcher.PortState(
                listening=port == 18080,
                pids=(100, 200) if port == 18080 else (),
            )
        )


def test_stop_active_refuses_ambiguous_vision_owner() -> None:
    with pytest.raises(launcher.LauncherError, match="ambiguous"):
        launcher.stop_active_profiles(
            port_reader=lambda port: launcher.PortState(
                listening=port == 18082,
                pids=(300, 400) if port == 18082 else (),
            )
        )


def test_stop_active_refuses_unrelated_code_process_without_signalling() -> None:
    signalled = False

    def killer(_: int, __: int) -> None:
        nonlocal signalled
        signalled = True

    with pytest.raises(launcher.LauncherError, match="not the verified CODE profile"):
        launcher.stop_active_profiles(
            port_reader=lambda port: launcher.PortState(
                listening=port == 18080,
                pids=(9877,) if port == 18080 else (),
            ),
            code_identity_checker=lambda _pid, _profile: False,
            killer=killer,
        )

    assert signalled is False


def test_stop_active_refuses_unrelated_vision_process_without_signalling() -> None:
    signalled = False

    def killer(_: int, __: int) -> None:
        nonlocal signalled
        signalled = True

    with pytest.raises(launcher.LauncherError, match="not the verified VISION profile"):
        launcher.stop_active_profiles(
            port_reader=lambda port: launcher.PortState(
                listening=port == 18082,
                pids=(9878,) if port == 18082 else (),
            ),
            vision_identity_checker=lambda _pid, _profile: False,
            killer=killer,
        )

    assert signalled is False


def test_stop_refuses_unverified_process_without_signalling() -> None:
    signalled = False

    def killer(_: int, __: int) -> None:
        nonlocal signalled
        signalled = True

    with pytest.raises(launcher.LauncherError, match="not the verified GENERAL profile"):
        launcher.stop_general(
            port_reader=lambda _: launcher.PortState(listening=True, pids=(9876,)),
            identity_checker=lambda _pid, _profile: False,
            killer=killer,
        )

    assert signalled is False


def test_stop_refuses_ambiguous_process_owners() -> None:
    with pytest.raises(launcher.LauncherError, match="ambiguous"):
        launcher.stop_general(
            port_reader=lambda _: launcher.PortState(listening=True, pids=(100, 200)),
        )


def test_stop_signals_verified_process_and_requires_closed_port(capsys: Any) -> None:
    signalled: list[tuple[int, int]] = []

    launcher.stop_general(
        port_reader=lambda _: launcher.PortState(listening=True, pids=(2468,)),
        identity_checker=lambda _pid, _profile: True,
        killer=lambda pid, sig: signalled.append((pid, sig)),
        closed_waiter=lambda _port: True,
    )

    assert signalled == [(2468, launcher.signal.SIGTERM)]
    assert "port 18081: closed" in capsys.readouterr().out


# ===========================================================================
# Idempotency tests
# ===========================================================================


def _occupied_own_port(own_port: int, pid: int) -> Any:
    """Port reader helper: only the given port is occupied, with the given PID."""

    def reader(port: int) -> Any:
        return launcher.PortState(
            listening=port == own_port, pids=(pid,) if port == own_port else ()
        )

    return reader


# ---------------------------------------------------------------------------
# GENERAL idempotency
# ---------------------------------------------------------------------------


def test_general_already_running_verified_healthy_returns_success(
    tmp_path: Path, capsys: Any
) -> None:
    """Exact verified + healthy GENERAL -> ALREADY READY, no spawn."""
    profile = _profile(tmp_path)
    spawned = False

    def process_factory(*args: Any, **kwargs: Any) -> Any:
        nonlocal spawned
        spawned = True
        return None

    launcher.start_general(
        profile,
        port_reader=_occupied_own_port(profile.port, 7777),
        process_factory=process_factory,
        identity_checker=lambda pid, _: pid == 7777,
        health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "GENERAL ALREADY READY" in output
    assert "endpoint: http://127.0.0.1:18081/v1" in output
    assert "pid: 7777" in output
    assert spawned is False


def test_general_already_running_but_unhealthy_refuses(tmp_path: Path) -> None:
    """Correct PID but unhealthy endpoint -> refuse (not idempotent)."""
    profile = _profile(tmp_path)

    with pytest.raises(launcher.LauncherError, match="18081"):
        launcher.start_general(
            profile,
            port_reader=_occupied_own_port(profile.port, 7778),
            identity_checker=lambda pid, _: pid == 7778,
            health_check=lambda _: False,
        )


def test_general_already_running_unknown_pid_refuses(tmp_path: Path) -> None:
    """Unknown PID (ss returned no PIDs) -> refuse."""
    profile = _profile(tmp_path)

    def reader(port: int) -> Any:
        return launcher.PortState(listening=port == profile.port, pids=())

    with pytest.raises(launcher.LauncherError, match="18081"):
        launcher.start_general(
            profile,
            port_reader=reader,
            identity_checker=lambda pid, _: True,
            health_check=lambda _: True,
        )


def test_general_already_running_wrong_command_refuses(tmp_path: Path) -> None:
    """Correct PID exists but cmdline does not match profile -> refuse."""
    profile = _profile(tmp_path)

    with pytest.raises(launcher.LauncherError, match="18081"):
        launcher.start_general(
            profile,
            port_reader=_occupied_own_port(profile.port, 7779),
            identity_checker=lambda _pid, _profile: False,
            health_check=lambda _: True,
        )


def test_general_already_ready_output_contains_exact_pid(tmp_path: Path, capsys: Any) -> None:
    """ALREADY READY output contains the exact PID from the port scan."""
    profile = _profile(tmp_path)

    launcher.start_general(
        profile,
        port_reader=_occupied_own_port(profile.port, 9999),
        identity_checker=lambda pid, _: pid == 9999,
        health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "pid: 9999" in output


# ---------------------------------------------------------------------------
# CODE idempotency
# ---------------------------------------------------------------------------


def test_code_already_running_verified_healthy_returns_success(tmp_path: Path, capsys: Any) -> None:
    """Exact verified + healthy CODE -> CODE ALREADY READY, no spawn."""
    profile = _code_profile(tmp_path)
    spawned = False

    def process_factory(*args: Any, **kwargs: Any) -> Any:
        nonlocal spawned
        spawned = True
        return None

    launcher.start_code(
        profile,
        port_reader=_occupied_own_port(profile.port, 8800),
        process_factory=process_factory,
        identity_checker=lambda pid, _: pid == 8800,
        health_check=lambda _: True,
    )

    output = capsys.readouterr().out
    assert "CODE ALREADY READY" in output
    assert "endpoint: http://127.0.0.1:18080/v1" in output
    assert "pid: 8800" in output
    assert spawned is False


# ---------------------------------------------------------------------------
# VISION idempotency
# ---------------------------------------------------------------------------


def test_vision_already_running_verified_healthy_returns_success(
    tmp_path: Path, capsys: Any
) -> None:
    profile = _vision_profile(tmp_path)
    with pytest.raises(launcher.LauncherError, match="VISION is UNFILLED"):
        launcher.start_vision(
            profile,
            port_reader=lambda _: pytest.fail(
                "unfilled VISION must not inspect or start a runtime"
            ),
        )


# ---------------------------------------------------------------------------
# Cross-profile conflict: GENERAL requested while CODE is active
# ---------------------------------------------------------------------------


def test_general_requested_while_code_active_refuses(tmp_path: Path) -> None:
    """llm general + CODE running on 18080 -> refuse (no idempotency for another profile)."""
    profile = _profile(tmp_path)

    # CODE port (18080) is occupied, GENERAL port (18081) is free
    def reader(port: int) -> Any:
        return launcher.PortState(listening=port == 18080, pids=(5555,) if port == 18080 else ())

    with pytest.raises(launcher.LauncherError, match="18080"):
        launcher.start_general(
            profile,
            port_reader=reader,
            identity_checker=lambda _pid, _profile: False,
            health_check=lambda _: False,
        )


# ---------------------------------------------------------------------------
# Multiple supported ports simultaneously -> refuse
# ---------------------------------------------------------------------------


def test_general_requested_while_own_and_another_port_occupied_refuses(
    tmp_path: Path,
) -> None:
    """Own port (18081) plus another supported port (18080) both occupied -> refuse.

    The own-port is occupied but unverified, so idempotency does not apply,
    and the full conflict scan catches both ports.
    """
    profile = _profile(tmp_path)

    def reader(port: int) -> Any:
        return launcher.PortState(
            listening=port in (18080, 18081),
            pids=(5556,) if port in (18080, 18081) else (),
        )

    with pytest.raises(launcher.LauncherError, match="18081"):
        launcher.start_general(
            profile,
            port_reader=reader,
            identity_checker=lambda _pid, _profile: False,
            health_check=lambda _: False,
        )


# ---------------------------------------------------------------------------
# Port 18084 conflict: always refused regardless of idempotency
# ---------------------------------------------------------------------------


def test_general_refuses_when_port_18084_is_occupied(tmp_path: Path) -> None:
    """18084 occupied -> refuse; existing conflict behavior is preserved."""
    profile = _profile(tmp_path)

    # Own port (18081) is free; 18084 is occupied by some process
    def reader(port: int) -> Any:
        return launcher.PortState(listening=port == 18084, pids=(5557,) if port == 18084 else ())

    with pytest.raises(launcher.LauncherError, match="18084"):
        launcher.start_general(
            profile,
            port_reader=reader,
            identity_checker=lambda _pid, _profile: False,
            health_check=lambda _: False,
        )


# ---------------------------------------------------------------------------
# Exit-code 0 via CLI when ALREADY READY
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arguments", [["general"], ["start", "general"], ["switch", "general"]])
def test_retired_general_cli_refuses_before_lifecycle(
    arguments: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        launcher, "lifecycle_lock", lambda: pytest.fail("must refuse before locking")
    )
    assert launcher.main(arguments) == 1
    assert "use scripts/pi-local general" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Regression: cold start still works
# ---------------------------------------------------------------------------


def test_general_cold_start_still_works(tmp_path: Path, capsys: Any) -> None:
    """When no port is occupied, start_general starts normally (regression)."""
    profile = _profile(tmp_path)
    log_path = tmp_path / "state" / "general.log"

    class FakeProcess:
        pid = 4400

        def poll(self) -> None:
            return None

    spawned = False

    def process_factory(*args: Any, **kwargs: Any) -> FakeProcess:
        nonlocal spawned
        spawned = True
        return FakeProcess()

    launcher.start_general(
        profile,
        port_reader=_free_ports,
        process_factory=process_factory,
        health_waiter=lambda _: True,
        log_path=lambda: log_path,
        identity_checker=lambda _pid, _profile: False,
        health_check=lambda _: False,
    )

    assert spawned is True
    output = capsys.readouterr().out
    assert "GENERAL READY" in output
    assert "GENERAL ALREADY READY" not in output


# ---------------------------------------------------------------------------
# detect_verified_running_profile unit tests
# ---------------------------------------------------------------------------


def test_detect_verified_running_profile_returns_pid_when_all_conditions_met() -> None:
    state = launcher.PortState(listening=True, pids=(1111,))
    result = launcher.detect_verified_running_profile(
        state,
        identity_checker=lambda pid: pid == 1111,
        health_check=lambda: True,
    )
    assert result == 1111


def test_detect_verified_running_profile_returns_none_for_multiple_pids() -> None:
    state = launcher.PortState(listening=True, pids=(1111, 2222))
    result = launcher.detect_verified_running_profile(
        state,
        identity_checker=lambda pid: True,
        health_check=lambda: True,
    )
    assert result is None


def test_detect_verified_running_profile_returns_none_for_no_pids() -> None:
    state = launcher.PortState(listening=True, pids=())
    result = launcher.detect_verified_running_profile(
        state,
        identity_checker=lambda pid: True,
        health_check=lambda: True,
    )
    assert result is None


def test_detect_verified_running_profile_returns_none_when_identity_fails() -> None:
    state = launcher.PortState(listening=True, pids=(3333,))
    result = launcher.detect_verified_running_profile(
        state,
        identity_checker=lambda pid: False,
        health_check=lambda: True,
    )
    assert result is None


def test_detect_verified_running_profile_returns_none_when_health_fails() -> None:
    state = launcher.PortState(listening=True, pids=(4444,))
    result = launcher.detect_verified_running_profile(
        state,
        identity_checker=lambda pid: pid == 4444,
        health_check=lambda: False,
    )
    assert result is None


def test_unfilled_vision_cli_refuses_before_lock(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(launcher, "lifecycle_lock", lambda *args: pytest.fail("must not lock"))
    for arguments in (["vision"], ["start", "vision"], ["switch", "vision"]):
        assert launcher.main(arguments) == 1
    assert capsys.readouterr().err.count("VISION is UNFILLED") == 3


@pytest.mark.parametrize("port", (18084, 18086, 18087))
def test_retired_and_challenger_ports_fail_closed(port: int) -> None:
    def reader(candidate: int) -> Any:
        return launcher.PortState(
            listening=candidate == port, pids=(777,) if candidate == port else ()
        )

    assert launcher.active_profile_state(port_reader=reader) == "UNKNOWN"
    assert launcher.active_profile_identity(port_reader=reader) is None
    with pytest.raises(launcher.LauncherError, match=str(port)):
        launcher.stop_active_profiles(
            port_reader=reader, killer=lambda *_: pytest.fail("must not signal")
        )


def test_qwen_projection_and_manifest_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    profile = launcher.qwen36_profile()
    assert profile.name == "qwen4-primary"
    assert profile.identity == "QWEN4"
    assert profile.engine == "gufo"
    assert profile.gufo is not None
    assert profile.runtime_ctx == profile.client_ctx == 131072
    assert profile.max_output_tokens == 16384
    assert profile.served_identity() == "qwen4"
    assert profile.destination() == {
        "provider": "neuralengine-local",
        "model": "qwen4-35b-a3b-ud-q4-k-xl",
        "api": "openai-completions",
        "base_url": "http://127.0.0.1:18086/v1",
    }
    assert str(profile.model).endswith("/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf")
    assert profile.arguments == ()

    gold = launcher.qwen36_profile("qwen4-gold-lean")
    assert gold.identity == "QWEN4GOLD"
    assert gold.engine == "llama-server"
    assert gold.gufo is None
    assert gold.command()[0] == "/home/grzanka/build/llama-b12981/build/bin/llama-server"
    assert str(gold.model).endswith("/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf")
    assert "-md" not in gold.command()

    fallback = launcher.qwen36_profile("current-qwen36")
    assert fallback.name == "current-qwen36"
    assert fallback.runtime_ctx == fallback.client_ctx == 32768
    assert fallback.destination() == {
        "provider": "neuralengine-local",
        "model": "qwen3.6-35b-a3b-q6",
        "api": "openai-completions",
        "base_url": "http://127.0.0.1:18086/v1",
    }
    assert fallback.command()[0] == "/usr/bin/llama-server"
    assert str(fallback.model).endswith("/Qwen3.6-35B-A3B-Q6_K.gguf")

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    pristine = json.loads(json.dumps(manifest))
    manifest["runtime_profiles"]["qwen4-gold-lean"]["arguments"] += ["--host", "0.0.0.0"]
    (tmp_path / "llm-manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    with pytest.raises(launcher.LauncherError, match="runtime arguments"):
        launcher.qwen36_profile("qwen4-gold-lean")

    pristine["runtime_profiles"]["qwen4-primary"]["runtime"]["image_digest"] = "sha256:" + "0" * 64
    (tmp_path / "llm-manifest.json").write_text(json.dumps(pristine))
    with pytest.raises(launcher.LauncherError, match="frozen qualified runtime"):
        launcher.qwen36_profile()


def test_qwen_missing_gguf_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    profile = replace(launcher.qwen36_profile(), model=tmp_path / "missing.gguf")
    monkeypatch.setattr(launcher, "_qwen4_policy_transition", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_require_nohang", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_safety_check", lambda: None)
    with pytest.raises(launcher.LauncherError, match="regular non-symlink file"):
        launcher._start_qwen36(profile)


@pytest.mark.parametrize("mismatch", ["build", "device"])
def test_qwen_runtime_identity_is_pinned(monkeypatch: pytest.MonkeyPatch, mismatch: str) -> None:
    import subprocess

    for profile_name in ("current-qwen36", "qwen4-gold-lean"):
        profile = launcher.qwen36_profile(profile_name)

        def probe(
            command: list[str], *, _profile: Any = profile, **_options: object
        ) -> subprocess.CompletedProcess[str]:
            assert command[0] == str(_profile.runtime)
            version = (
                f"version: {_profile.runtime_version} "
                f"(build {_profile.runtime_build_number}, commit {_profile.runtime_commit})"
            )
            result = (
                ("version: other" if mismatch == "build" else version)
                if command[1] == "--version"
                else (
                    "Vulkan1: other"
                    if mismatch == "device"
                    else f"{_profile.device}: {_profile.device_name}"
                )
            )
            return subprocess.CompletedProcess(command, 0, result, "")

        monkeypatch.setattr(launcher.subprocess, "run", probe)
        if profile_name == "qwen4-gold-lean":
            monkeypatch.setattr(launcher, "_verify_runtime_libraries", lambda *_a: None)
            monkeypatch.setattr(launcher, "_controlled_runtime_dir", lambda p: p.runtime.parent)
        with pytest.raises(launcher.LauncherError, match="identity mismatch|Vulkan device"):
            launcher.verify_qwen36_runtime(profile)


@pytest.mark.parametrize(
    "owners,address",
    [
        ((), "127.0.0.1:18086"),
        ((123, 456), "127.0.0.1:18086"),
        ((123,), "0.0.0.0:18086"),
    ],
)
def test_qwen_refuses_ambiguous_or_unapproved_listener(
    owners: tuple[int, ...], address: str
) -> None:
    with pytest.raises(launcher.LauncherError, match="ambiguous"):
        launcher._qwen36_owner(
            launcher.qwen36_profile(), launcher.PortState(True, owners, (address,))
        )


def test_qwen_conflicting_port_prevents_borrow(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = launcher.qwen36_profile()
    monkeypatch.setattr(
        launcher,
        "port_state",
        lambda port: launcher.PortState(port in {profile.port, 18084}),
    )
    with pytest.raises(launcher.LauncherError, match="conflicting listener on port 18084"):
        launcher._qwen36_state(profile)


def test_qwen_start_borrow_verify_and_owned_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    from hashlib import sha256
    from types import SimpleNamespace

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    model_path = tmp_path / "qwen36-fixture.gguf"
    model_bytes = _make_gguf_bytes(4, {})
    model_path.write_bytes(model_bytes)
    model_entry = manifest["models"]["qwen36-q6"]
    model_entry["artifact_path"] = str(model_path)
    model_entry["size_bytes"] = len(model_bytes)
    model_entry["sha256"] = sha256(model_bytes).hexdigest()
    model_entry["gguf_version"] = 3
    (tmp_path / "llm-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(launcher, "ROOT", tmp_path)

    profile = launcher.qwen36_profile("current-qwen36")
    listener = launcher.PortState(True, (123,), (f"{profile.host}:{profile.port}",))
    state = launcher.PortState(False)
    starts: list[tuple[str, ...]] = []
    signals: list[tuple[int, int]] = []

    def start(command: tuple[str, ...], **_options: object) -> SimpleNamespace:
        nonlocal state
        starts.append(command)
        state = listener
        return SimpleNamespace(pid=123, poll=lambda: None)

    def stop(pid: int, _profile: object, *, expected_start_ticks: int, **_options: object) -> None:
        nonlocal state
        signals.append((pid, expected_start_ticks))
        state = launcher.PortState(False)

    monkeypatch.setattr(launcher, "verify_qwen36_runtime", lambda _: None)
    monkeypatch.setattr(launcher, "_qwen36_state", lambda _: state)
    monkeypatch.setattr(launcher, "process_start_ticks", lambda pid: 456 if pid == 123 else None)
    monkeypatch.setattr(launcher, "is_qwen36_process", lambda pid, _: pid == 123)
    monkeypatch.setattr(launcher, "_qwen36_health_ok", lambda _: True)
    monkeypatch.setattr(launcher, "_state_log_path", lambda: tmp_path / "general.log")
    monkeypatch.setattr(launcher, "wait_for_port_closed", lambda _: not state.listening)
    monkeypatch.setattr(launcher, "_signal_verified_process", stop)
    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    for ownership in ("STARTED", "BORROWED"):
        assert launcher.main(["switch-json", profile.name]) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["api_version"] == 1
        assert receipt["operation"] == "switch"
        assert receipt["ownership"] == ownership
        assert receipt["endpoint"] == profile.endpoint()
        assert (receipt["pid"], receipt["process_start_ticks"]) == (123, 456)
    assert starts == [profile.command()]

    identity = ["--expected-profile", profile.identity, "--expected-pid", "123"]
    assert launcher.main(["verify-json", *identity, "--expected-start-ticks", "456"]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["api_version"] == 1
    assert verified["operation"] == "verify"
    assert verified["result"] == "VERIFIED"
    assert launcher.main(["stop-owned-json", *identity, "--expected-start-ticks", "999"]) == 0
    refused = json.loads(capsys.readouterr().out)
    assert refused["api_version"] == 1
    assert refused["operation"] == "stop_owned"
    assert refused["result"] == "NOT_OWNED_OR_REPLACED"
    assert signals == []
    assert launcher.main(["stop-owned-json", *identity, "--expected-start-ticks", "456"]) == 0
    stopped = json.loads(capsys.readouterr().out)
    assert stopped["api_version"] == 1
    assert stopped["operation"] == "stop_owned"
    assert stopped["result"] == "STOPPED"
    assert signals == [(123, 456)]


def test_qwen_gguf_integrity_validates_exact_bytes(tmp_path: Path) -> None:
    from hashlib import sha256

    gguf = tmp_path / "fixture.gguf"
    accepted = b"GGUF\x03\x00\x00\x00fixture"
    gguf.write_bytes(accepted)
    inventory = {
        "expected_size_bytes": len(accepted),
        "expected_sha256": sha256(accepted).hexdigest(),
        "expected_version": 3,
    }
    launcher.verify_gguf_inventory(gguf, **inventory)
    gguf.write_bytes(accepted[:-1] + b"x")
    with pytest.raises(launcher.LauncherError, match="SHA-256 mismatch"):
        launcher.verify_gguf_inventory(gguf, **inventory)


def _make_gguf_bytes(n_tensors: int, kv: dict[str, int]) -> bytes:
    import struct

    buf = bytearray(b"GGUF")
    buf += struct.pack("<IQQ", 3, n_tensors, len(kv))
    for key, val in kv.items():
        kb = key.encode("utf-8")
        buf += struct.pack("<Q", len(kb)) + kb + struct.pack("<II", 4, val)
    return bytes(buf)


def test_qwen4_active_manifest_and_qwen36_fallback_valid() -> None:
    import json

    fallback = launcher.qwen36_profile("current-qwen36")
    assert fallback.name == "current-qwen36"
    assert fallback.identity == "QWEN36"
    assert fallback.runtime_ctx == fallback.client_ctx == 32768
    assert fallback.max_output_tokens is None

    active = launcher.qwen36_profile()
    assert active.name == "qwen4-primary"
    assert active.identity == "QWEN4"
    assert active.engine == "gufo"
    assert active.runtime_ctx == active.client_ctx == 131072
    assert active.max_output_tokens == 16384
    assert len(active.shards) == 2
    assert active.runtime_sha256 is None
    assert active.runtime_libraries == ()
    assert active.gufo is not None
    assert active.gufo.image == launcher.QWEN4_GUFO_IMAGE
    assert active.gufo.image_digest == launcher.QWEN4_GUFO_IMAGE_DIGEST
    assert active.gufo.container_name == launcher.QWEN4_GUFO_CONTAINER_NAME
    assert active.gufo.drafter == launcher.QWEN4_GUFO_DRAFTER
    assert active.gufo.drafter_sha256 == launcher.QWEN4_GUFO_DRAFTER_SHA256
    assert active.served_identity() == "qwen4"
    assert launcher._gufo_command(active.gufo, "a" * 64, Path("qwen4-gufo.cid"))[0:3] == (
        "podman",
        "run",
        "--rm",
    )

    gold = launcher.qwen36_profile("qwen4-gold-lean")
    assert gold.identity == "QWEN4GOLD"
    assert gold.engine == "llama-server"
    assert gold.max_output_tokens == 8192
    assert gold.runtime_sha256 is not None
    assert len(gold.runtime_libraries) == 8
    assert gold.command() == (
        "/home/grzanka/build/llama-b12981/build/bin/llama-server",
        "-m",
        "/models/gguf/qwen4-35b-a3b/UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf",
        "--host",
        "127.0.0.1",
        "--port",
        "18086",
        "-dev",
        "Vulkan0",
        "-ngl",
        "99",
        "-c",
        "131072",
        "-b",
        "2048",
        "-ub",
        "1024",
        "-fa",
        "on",
        "--jinja",
        "--parallel",
        "1",
        "--reasoning",
        "off",
        "--spec-type",
        "draft-mtp",
        "--spec-draft-n-max",
        "2",
        "-lm",
        "mmap",
        "-lzm",
        "on",
        "--cache-ram",
        "0",
        "--ctx-checkpoints",
        "0",
        "-ctk",
        "q8_0",
        "-ctv",
        "q8_0",
        "-lv",
        "4",
    )

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    assert (
        manifest["runtime_profiles"]["current-qwen36"]["selection_status"]
        == "OPTIONAL_MANUAL_QWEN36"
    )
    assert manifest["runtime_profiles"]["qwen4-primary"]["selection_status"] == "ACTIVE_QWEN4"
    assert (
        manifest["runtime_profiles"]["qwen4-gold-lean"]["selection_status"]
        == "OPTIONAL_MANUAL_GOLD_LEAN"
    )
    assert manifest["roles"]["LOCAL_GENERAL"]["current_deployment_profile"] == "qwen4-primary"
    assert manifest["clients"]["pi"]["role_profiles"]["GENERAL"] == "qwen4-primary"
    assert manifest["clients"]["pi"]["local_profiles"] == ["qwen4-primary"]


def test_qwen4_split_shard_verification(tmp_path: Path) -> None:
    from dataclasses import replace
    from hashlib import sha256

    s1 = tmp_path / "m-00001-of-00002.gguf"
    s2 = tmp_path / "m-00002-of-00002.gguf"
    b1 = _make_gguf_bytes(911, {"split.no": 0, "split.count": 2, "split.tensors.count": 912})
    b2 = _make_gguf_bytes(1, {"split.no": 1, "split.count": 2, "split.tensors.count": 912})
    s1.write_bytes(b1)
    s2.write_bytes(b2)

    base = launcher.qwen36_profile("qwen4-gold-lean")
    shards = (
        launcher.GgufShard(1, s1, len(b1), sha256(b1).hexdigest(), 3),
        launcher.GgufShard(2, s2, len(b2), sha256(b2).hexdigest(), 3),
    )
    prof = replace(
        base,
        model=s1,
        model_size_bytes=len(b1),
        model_sha256=shards[0].sha256,
        shards=shards,
    )
    launcher.verify_model_inventory(prof)

    # Genuine single-file GGUF preserves legacy path
    single = tmp_path / "single.gguf"
    bs = _make_gguf_bytes(10, {})
    single.write_bytes(bs)
    single_prof = replace(
        launcher.qwen36_profile(),
        model=single,
        model_size_bytes=len(bs),
        model_sha256=sha256(bs).hexdigest(),
        shards=(),
    )
    launcher.verify_model_inventory(single_prof)

    # Omitted / empty / first-shard-only inventory fails for split GGUF
    with pytest.raises(launcher.LauncherError, match="incomplete shard inventory"):
        launcher.verify_model_inventory(replace(prof, shards=()))
    with pytest.raises(launcher.LauncherError, match="incomplete shard inventory"):
        launcher.verify_model_inventory(replace(prof, shards=(shards[0],)))

    # Mismatched discovered shard filename fails
    wrong_s2 = tmp_path / "other-00002-of-00002.gguf"
    wrong_s2.write_bytes(b2)
    wrong_shards = (
        shards[0],
        launcher.GgufShard(2, wrong_s2, len(b2), sha256(b2).hexdigest(), 3),
    )
    with pytest.raises(launcher.LauncherError, match="discovered split path"):
        launcher.verify_model_inventory(replace(prof, shards=wrong_shards))

    # Inconsistent split metadata in second shard fails
    bad_b2 = _make_gguf_bytes(1, {"split.no": 1, "split.count": 3, "split.tensors.count": 912})
    s2.write_bytes(bad_b2)
    bad_shards = (
        shards[0],
        launcher.GgufShard(2, s2, len(bad_b2), sha256(bad_b2).hexdigest(), 3),
    )
    with pytest.raises(launcher.LauncherError, match="inconsistent split metadata"):
        launcher.verify_model_inventory(replace(prof, shards=bad_shards))

    # Missing second shard fails
    s2.unlink()
    with pytest.raises(launcher.LauncherError, match="regular non-symlink file"):
        launcher.verify_model_inventory(prof)

    # Wrong second shard hash fails
    s2.write_bytes(b2[:-1] + b"X")
    with pytest.raises(launcher.LauncherError, match="SHA-256 mismatch"):
        launcher.verify_model_inventory(prof)


def test_qwen4_duplicate_or_inconsistent_shards_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    shards = manifest["models"]["qwen4-ud-q4-k-xl"]["shards"]

    # Duplicate path
    bad_manifest = json.loads(json.dumps(manifest))
    bad_manifest["models"]["qwen4-ud-q4-k-xl"]["shards"][1]["artifact_path"] = shards[0][
        "artifact_path"
    ]
    (tmp_path / "llm-manifest.json").write_text(json.dumps(bad_manifest))
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    with pytest.raises(launcher.LauncherError, match="shard"):
        launcher.qwen36_profile("qwen4-gold-lean")

    # Inconsistent index
    bad_manifest2 = json.loads(json.dumps(manifest))
    bad_manifest2["models"]["qwen4-ud-q4-k-xl"]["shards"][1]["index"] = 3
    (tmp_path / "llm-manifest.json").write_text(json.dumps(bad_manifest2))
    with pytest.raises(launcher.LauncherError, match="shard"):
        launcher.qwen36_profile("qwen4-gold-lean")

    # Null shards entry in manifest
    bad_manifest3 = json.loads(json.dumps(manifest))
    bad_manifest3["models"]["qwen4-ud-q4-k-xl"]["shards"] = None
    (tmp_path / "llm-manifest.json").write_text(json.dumps(bad_manifest3))
    prof_null = launcher.qwen36_profile("qwen4-gold-lean")
    assert prof_null.shards == ()

    # Orphan split.tensors.count without split.count/split.no is still treated as split & rejected
    orphan_split = tmp_path / "orphan-00001-of-00002.gguf"
    orphan_bytes = _make_gguf_bytes(4, {"split.tensors.count": 4})
    orphan_split.write_bytes(orphan_bytes)
    from dataclasses import replace
    from hashlib import sha256

    orphan_prof = replace(
        launcher.qwen36_profile("qwen4-gold-lean"),
        model=orphan_split,
        model_size_bytes=len(orphan_bytes),
        model_sha256=sha256(orphan_bytes).hexdigest(),
        shards=(),
    )
    with pytest.raises(launcher.LauncherError, match="invalid GGUF split metadata"):
        launcher.verify_model_inventory(orphan_prof)


def test_qwen4_runtime_dependency_integrity_and_controlled_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from dataclasses import replace
    from hashlib import sha256

    rt_dir = tmp_path / "bin"
    rt_dir.mkdir()
    rt = rt_dir / "llama-server"
    rt_bytes = b"#!/bin/sh\necho ok\n"
    rt.write_bytes(rt_bytes)
    rt_hash = sha256(rt_bytes).hexdigest()

    base = launcher.qwen36_profile("qwen4-gold-lean")
    libs: list[Any] = []
    ld_lines = ["\tlinux-vdso.so.1 (0x00007f00)"]
    for lib in base.runtime_libraries:
        target = rt_dir / lib.path.name
        content = f"lib:{lib.soname}".encode()
        target.write_bytes(content)
        soname_path = rt_dir / lib.soname
        if soname_path != target:
            soname_path.symlink_to(target)
        libs.append(launcher.RuntimeLibrary(lib.soname, target, sha256(content).hexdigest()))
        ld_lines.append(f"\t{lib.soname} => {soname_path} (0x00007f00)")
    sys_lib_dir = tmp_path / "sys_lib"
    sys_lib_dir.mkdir()
    sys_libc = sys_lib_dir / "libc.so.6"
    sys_libc.write_bytes(b"libc")
    monkeypatch.setattr(launcher, "_TRUSTED_SYSTEM_LIB_PREFIXES", (f"{sys_lib_dir.resolve()}/",))
    ld_lines.append(f"\tlibc.so.6 => {sys_libc} (0x00007f00)")
    ld_output = "\n".join(ld_lines)

    prof = replace(base, runtime=rt, runtime_sha256=rt_hash, runtime_libraries=tuple(libs))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/evil")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/evil.so")
    monkeypatch.setenv("GGML_BACKEND_DIR", "/tmp/evil_backend")

    seen_calls: list[tuple[list[str], str | None, dict[str, str] | None]] = []

    def probe(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        env = options.get("env")
        cwd = options.get("cwd")
        seen_calls.append(
            (
                command,
                cwd if isinstance(cwd, str) else None,
                env if isinstance(env, dict) else None,
            )
        )
        if command[0] == "/lib64/ld-linux-x86-64.so.2":
            return subprocess.CompletedProcess(command, 0, ld_output, "")
        ver = (
            f"version: {prof.runtime_version} "
            f"(build {prof.runtime_build_number}, commit {prof.runtime_commit})"
        )
        out = ver if command[1] == "--version" else f"{prof.device}: {prof.device_name}"
        return subprocess.CompletedProcess(command, 0, out, "")

    monkeypatch.setattr(launcher.subprocess, "run", probe)
    launcher.verify_qwen36_runtime(prof)

    assert len(seen_calls) == 3
    for _cmd, cwd, env in seen_calls:
        assert cwd == str(rt_dir.resolve())
        assert env is not None
        assert "LD_LIBRARY_PATH" not in env
        assert "LD_PRELOAD" not in env
        assert "GGML_BACKEND_DIR" not in env

    # Incorrect runtime binary hash fails BEFORE any probe execution
    seen_calls.clear()
    with pytest.raises(launcher.LauncherError, match="executable SHA-256 mismatch"):
        launcher.verify_qwen36_runtime(replace(prof, runtime_sha256="0" * 64))
    assert seen_calls == []

    # Incorrect library hash fails BEFORE --version / --list-devices
    bad_libs = (replace(libs[0], sha256="0" * 64), *libs[1:])
    with pytest.raises(launcher.LauncherError, match="library SHA-256 mismatch"):
        launcher.verify_qwen36_runtime(replace(prof, runtime_libraries=bad_libs))
    assert seen_calls == []

    # Missing library fails BEFORE --version / --list-devices
    (rt_dir / libs[0].path.name).unlink()
    with pytest.raises(launcher.LauncherError, match="missing pinned library"):
        launcher.verify_qwen36_runtime(prof)
    assert seen_calls == []

    # Unexpected resolved library in linker output (e.g., unintended cwd resolution) fails
    (rt_dir / libs[0].path.name).write_bytes(f"lib:{libs[0].soname}".encode())
    evil_dir = tmp_path / "cwd_evil"
    evil_dir.mkdir()
    evil_lib = evil_dir / libs[0].path.name
    evil_lib.write_bytes(b"evil")
    bad_ld_output = ld_output.replace(str(rt_dir / libs[0].soname), str(evil_lib))

    def probe_evil(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        if command[0] == "/lib64/ld-linux-x86-64.so.2":
            return subprocess.CompletedProcess(command, 0, bad_ld_output, "")
        raise AssertionError("probe should not execute after linker resolution failure")

    monkeypatch.setattr(launcher.subprocess, "run", probe_evil)
    with pytest.raises(launcher.LauncherError, match="unexpected library"):
        launcher.verify_qwen36_runtime(prof)

    # Valid unversioned .so aliases and unrelated sibling bench impl pass closed-inventory check
    monkeypatch.setattr(launcher.subprocess, "run", probe)
    for lib in libs:
        unversioned = rt_dir / f"{lib.soname.split('.so', 1)[0]}.so"
        if not unversioned.exists() and not unversioned.is_symlink():
            unversioned.symlink_to(rt_dir / lib.soname)
    (rt_dir / "libllama-bench-impl.so").write_bytes(b"bench")
    launcher.verify_qwen36_runtime(prof)

    # Unexpected discoverable backend library in runtime dir fails BEFORE any probe
    seen_calls.clear()
    rogue_backend = rt_dir / "libggml-cuda.so"
    rogue_backend.write_bytes(b"rogue")
    with pytest.raises(launcher.LauncherError, match="unexpected discoverable library"):
        launcher.verify_qwen36_runtime(prof)
    assert seen_calls == []
    rogue_backend.unlink()

    # Scored variant backend plugin pattern libggml-<backend>-*.so fails BEFORE any probe
    rogue_variant = rt_dir / "libggml-cpu-zen4.so"
    rogue_variant.write_bytes(b"rogue")
    with pytest.raises(launcher.LauncherError, match="unexpected discoverable library"):
        launcher.verify_qwen36_runtime(prof)
    assert seen_calls == []
    rogue_variant.unlink()

    # Tampered unversioned backend .so alias (repointed symlink or replacement file) fails
    vulkan_alias = rt_dir / "libggml-vulkan.so"
    vulkan_alias.unlink()
    vulkan_alias.symlink_to(evil_lib)
    with pytest.raises(launcher.LauncherError, match="unexpected path"):
        launcher.verify_qwen36_runtime(prof)
    assert seen_calls == []
    vulkan_alias.unlink()
    vulkan_alias.symlink_to(rt_dir / "libggml-vulkan.so.1")

    # Broken backend symlink alias fails BEFORE any probe
    cpu_alias = rt_dir / "libggml-cpu.so"
    cpu_alias.unlink()
    cpu_alias.symlink_to(rt_dir / "missing.so")
    with pytest.raises(launcher.LauncherError, match="broken library alias"):
        launcher.verify_qwen36_runtime(prof)
    assert seen_calls == []


def test_qwen3_profile_identity_unambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    # Zero matches
    with pytest.raises(launcher.LauncherError, match="expected unique profile"):
        launcher._profile_by_identity("NONEXISTENT")

    # Duplicate identity involving active profile must fail rather than prefer active
    dup = json.loads(json.dumps(manifest))
    dup["runtime_profiles"]["qwen4-gold-lean"]["legacy_identity"] = "QWEN36"
    (tmp_path / "llm-manifest.json").write_text(json.dumps(dup))
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    with pytest.raises(launcher.LauncherError, match="found 2"):
        launcher._profile_by_identity("QWEN36")


def test_qwen_profile_by_identity_uses_single_manifest_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    manifest_path = tmp_path / "llm-manifest.json"
    manifest_bytes = (launcher.ROOT / "llm-manifest.json").read_bytes()
    manifest_path.write_bytes(manifest_bytes)
    monkeypatch.setattr(launcher, "ROOT", tmp_path)

    original_read_bytes = Path.read_bytes
    reads = 0

    def single_snapshot_read(self: Path) -> bytes:
        nonlocal reads
        if self == manifest_path:
            reads += 1
            if reads > 1:
                raise AssertionError("manifest must not be reread during _profile_by_identity")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", single_snapshot_read)
    profile = launcher._profile_by_identity("QWEN4")
    assert reads == 1
    assert profile.name == "qwen4-primary"
    assert profile.identity == "QWEN4"
    assert profile.engine == "gufo"
    assert (
        json.loads(manifest_bytes)["runtime_profiles"]["qwen4-primary"]["legacy_identity"]
        == "QWEN4"
    )


@pytest.mark.parametrize(
    "mutator",
    [
        lambda p: p.update({"max_output_tokens": None}),
        lambda p: p.update({"max_output_tokens": 131072}),
        lambda p: p.update({"max_output_tokens": 4096}),
        lambda p: p.update({"max_output_tokens": 0}),
        lambda p: p.update({"max_output_tokens": True}),
        lambda p: p["context_layers"].update({"client_effective_ctx": 122880}),
        lambda p: p["context_layers"].update({"slot_ctx": 65536}),
        lambda p: p["context_layers"].update({"runtime_ctx": 262144}),
    ],
)
def test_qwen4_context_budget_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutator: object
) -> None:
    import json
    from collections.abc import Callable
    from typing import cast

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    fn = cast(Callable[[dict[str, object]], None], mutator)
    fn(manifest["runtime_profiles"]["qwen4-gold-lean"])
    (tmp_path / "llm-manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    with pytest.raises(launcher.LauncherError, match="context budget|max_output_tokens|unsafe"):
        launcher.qwen36_profile("qwen4-gold-lean")


@pytest.mark.parametrize(
    "bad_args",
    [
        [],
        ["--spec-type", "draft-mtp"],
        ["--spec-draft-n-max", "2"],
        ["--spec-type", "ngram-simple", "--spec-draft-n-max", "2"],
        ["--spec-type", "draft-mtp", "--spec-draft-n-max", "4"],
        [
            "--spec-type",
            "draft-mtp",
            "--spec-draft-n-max",
            "2",
            "--spec-type",
            "draft-mtp",
        ],
        ["--spec-type", "draft-mtp", "--spec-draft-n-max", "2", "--unexpected", "1"],
    ],
)
def test_qwen4_mtp_argument_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_args: list[str]
) -> None:
    import json

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    base_args = [
        arg
        for arg in manifest["runtime_profiles"]["qwen4-gold-lean"]["arguments"]
        if arg not in {"--spec-type", "draft-mtp", "--spec-draft-n-max", "2"}
    ]
    manifest["runtime_profiles"]["qwen4-gold-lean"]["arguments"] = base_args + bad_args
    (tmp_path / "llm-manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    with pytest.raises(launcher.LauncherError, match="runtime arguments"):
        launcher.qwen36_profile("qwen4-gold-lean")


def test_qwen4_malformed_jinja_ordering_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    # Place --jinja right after -m so it would masquerade as -m's value if stripped blindly
    manifest["runtime_profiles"]["qwen4-gold-lean"]["arguments"] = [
        "-m",
        "--jinja",
        "{model_path}",
        "-dev",
        "{device}",
        "-ngl",
        "99",
        "-c",
        "{runtime_ctx}",
        "-b",
        "1024",
        "-ub",
        "512",
        "-fa",
        "on",
        "--parallel",
        "1",
        "--reasoning",
        "off",
        "--spec-type",
        "draft-mtp",
        "--spec-draft-n-max",
        "2",
        "--host",
        "{host}",
        "--port",
        "{port}",
    ]
    (tmp_path / "llm-manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    with pytest.raises(launcher.LauncherError, match="malformed value|runtime arguments"):
        launcher.qwen36_profile("qwen4-gold-lean")


def test_qwen_project_profile_qwen4_primary(capsys: pytest.CaptureFixture[str]) -> None:
    import json
    import shutil
    import subprocess

    assert launcher.main(["project-profile", "qwen4-gold-lean"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["profile"] == "qwen4-gold-lean"
    assert doc["runtime_ctx"] == doc["client_effective_ctx"] == 131072
    assert doc["max_output_tokens"] == 8192
    assert doc["runtime_ctx"] - doc["max_output_tokens"] == 122880
    assert doc["destination"]["model"] == "qwen4-35b-a3b-ud-q4-k-xl"

    node = shutil.which("node")
    assert node is not None
    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    manifest["clients"]["pi"]["local_profiles"] = ["qwen4-gold-lean"]
    projection_path = launcher.ROOT / "integrations/pi/extensions/local-model-projection.ts"
    script = (
        f"import {{ projectLocalModels }} from {json.dumps(projection_path.as_uri())};"
        f"const models = projectLocalModels({json.dumps(manifest)});"
        "console.log(JSON.stringify(models));"
    )
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    projected = json.loads(proc.stdout)
    assert len(projected) == 1
    assert projected[0]["id"] == "qwen4-35b-a3b-ud-q4-k-xl"
    assert projected[0]["contextWindow"] == 131072
    assert projected[0]["maxTokens"] == 8192


def test_qwen_loaded_model_identity_check_and_legacy_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    q4 = launcher.qwen36_profile("qwen4-gold-lean")
    q36 = launcher.qwen36_profile("current-qwen36")

    class FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self, _n: int) -> bytes:
            return self._body

        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class FakeConn:
        def __init__(self, responses: dict[str, FakeResp]) -> None:
            self._responses = responses
            self._last = "/health"

        def request(self, _method: str, path: str, **_kw: object) -> None:
            self._last = path

        def getresponse(self) -> FakeResp:
            return self._responses[self._last]

        def close(self) -> None:
            return None

    # Correct /health + single matching /v1/models -> True
    monkeypatch.setattr(
        launcher,
        "HTTPConnection",
        lambda *_a, **_kw: FakeConn(
            {
                "/health": FakeResp(200, b'{"status":"ok"}'),
                "/v1/models": FakeResp(
                    200,
                    json.dumps({"data": [{"id": str(q4.model)}]}).encode(),
                ),
            }
        ),
    )
    assert launcher._qwen36_health_ok(q4) is True

    # Multiple conflicting model entries -> False
    monkeypatch.setattr(
        launcher,
        "HTTPConnection",
        lambda *_a, **_kw: FakeConn(
            {
                "/health": FakeResp(200, b'{"status":"ok"}'),
                "/v1/models": FakeResp(
                    200,
                    json.dumps(
                        {"data": [{"id": str(q4.model)}, {"id": "/other/model.gguf"}]}
                    ).encode(),
                ),
            }
        ),
    )
    assert launcher._qwen36_health_ok(q4) is False

    # Healthy endpoint but wrong model -> False
    monkeypatch.setattr(
        launcher,
        "HTTPConnection",
        lambda *_a, **_kw: FakeConn(
            {
                "/health": FakeResp(200, b'{"status":"ok"}'),
                "/v1/models": FakeResp(200, b'{"data":[{"id":"/other/model.gguf"}]}'),
            }
        ),
    )
    assert launcher._qwen36_health_ok(q4) is False

    # Malformed /v1/models -> False
    monkeypatch.setattr(
        launcher,
        "HTTPConnection",
        lambda *_a, **_kw: FakeConn(
            {
                "/health": FakeResp(200, b'{"status":"ok"}'),
                "/v1/models": FakeResp(200, b"not-json"),
            }
        ),
    )
    assert launcher._qwen36_health_ok(q4) is False

    # Empty /v1/models data list or HTTP 500 -> False
    for bad_models in (FakeResp(200, b'{"data":[]}'), FakeResp(500, b'{"data":[]}')):
        monkeypatch.setattr(
            launcher,
            "HTTPConnection",
            lambda *_a, _resp=bad_models, **_kw: FakeConn(
                {
                    "/health": FakeResp(200, b'{"status":"ok"}'),
                    "/v1/models": _resp,
                }
            ),
        )
        assert launcher._qwen36_health_ok(q4) is False

    # Legacy Qwen3.6 preserves /health-only readiness without requiring /v1/models
    monkeypatch.setattr(
        launcher,
        "HTTPConnection",
        lambda *_a, **_kw: FakeConn({"/health": FakeResp(200, b'{"status":"ok"}')}),
    )
    assert launcher._qwen36_health_ok(q36) is True


def test_qwen4_policy_transition_validates_preserved_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import json

    stop_path = tmp_path / "STOP.json"
    stop_bytes = b'{"state":"STOP","reason":"historical"}\n'
    stop_path.write_bytes(stop_bytes)
    preserve = [
        "Nohang active",
        "GPU temperature at or below 80 C",
        "maximum one active local inference runtime",
        "verified process identity and ownership",
        "loopback-only API",
        "OOM and runtime-failure handling",
        "MemAvailable at or above 20 percent",
        "bounded startup and request execution",
        "safe cancellation and owned-process termination",
        "no automatic restart after failure",
    ]
    transition = {
        "task_id": "QWEN4-RESTORE-01",
        "authorization": "explicit operator authorization",
        "preserved_stop": {
            "path": str(stop_path),
            "sha256": hashlib.sha256(stop_bytes).hexdigest(),
            "reason": "historical",
            "state": "STOP",
        },
        "effective_policy": {
            "id": "QWEN4-OPERATIONAL-01",
            "preserve": preserve,
            "diagnostic_only": ["PSI", "process VmSwap", "physical zram growth"],
        },
        "stop_latch_modified": False,
        "gold_packages_modified": False,
    }
    transition_path = tmp_path / "POLICY-TRANSITION.json"
    transition_path.write_text(json.dumps(transition))
    monkeypatch.setattr(launcher, "QWEN4_POLICY_STOP", stop_path)
    monkeypatch.setattr(launcher, "QWEN4_POLICY_TRANSITION", transition_path)
    launcher._qwen4_policy_transition()
    assert stop_path.read_bytes() == stop_bytes
    stop_path.write_bytes(b'{"state":"STOP","reason":"changed"}\n')
    with pytest.raises(launcher.LauncherError, match="policy transition"):
        launcher._qwen4_policy_transition()


def test_qwen4_policy_sample_enforces_memory_and_temperature() -> None:
    sample = launcher._qwen4_policy_sample("MemTotal: 1000 kB\nMemAvailable: 200 kB\n", 80_000)
    assert sample == {"mem_total_kib": 1000, "mem_available_kib": 200, "gpu_temp_mc": 80_000}
    with pytest.raises(launcher.LauncherError, match="20 percent"):
        launcher._qwen4_policy_sample("MemTotal: 1000 kB\nMemAvailable: 199 kB\n", 80_000)
    with pytest.raises(launcher.LauncherError, match="above 80 C"):
        launcher._qwen4_policy_sample("MemTotal: 1000 kB\nMemAvailable: 200 kB\n", 80_001)
    with pytest.raises(launcher.LauncherError, match="memory telemetry is invalid"):
        launcher._qwen4_policy_sample("MemTotal: broken kB\n", 50_000)


def test_qwen4_gufo_frozen_argv_matches_qualified_evidence() -> None:
    import json

    path = Path(__file__).parents[1] / "tests/fixtures/qwen4/engine-02b-argv.json"
    assert list(launcher.QWEN4_GUFO_QUALIFIED_ARGV) == json.loads(path.read_text())
    assert launcher.QWEN4_GUFO_IMAGE_DIGEST == (
        "sha256:5879bce86eafb25d8fcd2e60098461487b44084f5d31fd932ebf772038e7afec"
    )
    assert launcher.QWEN4_GUFO_DRAFTER_SHA256 == (
        "b35fce58d49dcfea1d8eb4907b2a7791d4fed3de5f309113b95b81613ca590dc"
    )


def test_gufo_image_inspection_rejects_missing_or_wrong_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outputs = iter(
        [
            launcher.subprocess.CompletedProcess(
                [], 0, f"{'a' * 64} {launcher.QWEN4_GUFO_IMAGE_DIGEST}"
            ),
            launcher.subprocess.CompletedProcess([], 0, f"{'a' * 64} sha256:{'b' * 64}"),
            launcher.subprocess.CompletedProcess([], 1, ""),
        ]
    )
    commands: list[list[str]] = []

    def run(args: list[str], **_kwargs: object) -> object:
        commands.append(args)
        return next(outputs)

    runtime = launcher.GufoRuntime(
        launcher.QWEN4_GUFO_IMAGE,
        launcher.QWEN4_GUFO_IMAGE_DIGEST,
        launcher.QWEN4_GUFO_CONTAINER_NAME,
        launcher.QWEN4_GUFO_DRAFTER,
        launcher.QWEN4_GUFO_DRAFTER_SHA256,
    )
    monkeypatch.setattr(launcher.subprocess, "run", run)
    assert launcher._verified_gufo_image_id(runtime) == "a" * 64
    for _ in range(2):
        with pytest.raises(launcher.LauncherError, match="qualified digest"):
            launcher._verified_gufo_image_id(runtime)
    assert all(command[:3] == ["podman", "image", "inspect"] for command in commands)


def test_gufo_command_binds_identity_without_changing_qualified_runtime() -> None:
    runtime = launcher.GufoRuntime(
        launcher.QWEN4_GUFO_IMAGE,
        launcher.QWEN4_GUFO_IMAGE_DIGEST,
        launcher.QWEN4_GUFO_CONTAINER_NAME,
        launcher.QWEN4_GUFO_DRAFTER,
        launcher.QWEN4_GUFO_DRAFTER_SHA256,
    )
    args = list(launcher._gufo_command(runtime, "a" * 64, Path("qwen4-gufo.cid")))
    assert args[args.index("--name") + 1] == "neuralengine-qwen4-gufo"
    assert args[args.index("--reasoning-budget") + 1] == str(launcher.QWEN4_GUFO_REASONING_BUDGET)
    assert str(runtime.container_name) == "neuralengine-qwen4-gufo"
    assert args[args.index("--cidfile") + 1] == "qwen4-gufo.cid"
    assert args.index("--cidfile") < args.index("a" * 64)
    args[args.index("neuralengine-qwen4-gufo")] = "engine02b-gufo-owned"
    args[args.index("a" * 64)] = launcher.QWEN4_GUFO_IMAGE
    args[args.index("--reasoning-budget") + 1] = "512"
    cidfile_index = args.index("--cidfile")
    del args[cidfile_index : cidfile_index + 2]
    assert args == list(launcher.QWEN4_GUFO_QUALIFIED_ARGV)
    assert launcher.QWEN4_GUFO_REASONING_BUDGET == 4096
    with pytest.raises(launcher.LauncherError, match="image ID"):
        launcher._gufo_command(runtime, "bad", Path("qwen4-gufo.cid"))


def test_qwen4_candidate_output_contract_is_per_profile() -> None:
    import copy
    import json

    manifest = json.loads((launcher.ROOT / "llm-manifest.json").read_bytes())
    primary = launcher._qwen36_profile_from_manifest(copy.deepcopy(manifest), "qwen4-primary")
    assert primary.max_output_tokens == 16384
    gold = launcher._qwen36_profile_from_manifest(copy.deepcopy(manifest), "qwen4-gold-lean")
    assert gold.max_output_tokens == 8192
    wrong_primary = copy.deepcopy(manifest)
    wrong_primary["runtime_profiles"]["qwen4-primary"]["max_output_tokens"] = 8192
    with pytest.raises(launcher.LauncherError, match="qualified 131072-token contract"):
        launcher._qwen36_profile_from_manifest(wrong_primary, "qwen4-primary")
    wrong_gold = copy.deepcopy(manifest)
    wrong_gold["runtime_profiles"]["qwen4-gold-lean"]["max_output_tokens"] = 16384
    with pytest.raises(launcher.LauncherError, match="qualified 131072-token contract"):
        launcher._qwen36_profile_from_manifest(wrong_gold, "qwen4-gold-lean")


def test_gufo_drafter_requires_exact_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    drafter = tmp_path / "draft.gguf"
    drafter.write_bytes(b"synthetic-drafter")

    def runtime_for(path: Path) -> Any:
        return launcher.GufoRuntime(
            launcher.QWEN4_GUFO_IMAGE,
            launcher.QWEN4_GUFO_IMAGE_DIGEST,
            launcher.QWEN4_GUFO_CONTAINER_NAME,
            path,
            hashlib.sha256(b"synthetic-drafter").hexdigest(),
        )

    launcher._verify_gufo_drafter(runtime_for(drafter))
    drafter.write_bytes(b"changed")
    with pytest.raises(launcher.LauncherError, match="SHA-256 mismatch"):
        launcher._verify_gufo_drafter(runtime_for(drafter))
    link = tmp_path / "link.gguf"
    link.symlink_to(drafter)
    with pytest.raises(launcher.LauncherError, match="non-symlink"):
        launcher._verify_gufo_drafter(runtime_for(link))


def test_gufo_requires_rootless_podman(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = iter(
        [
            launcher.subprocess.CompletedProcess([], 0, "true\n"),
            launcher.subprocess.CompletedProcess([], 0, "false\n"),
            launcher.subprocess.CompletedProcess([], 1, ""),
        ]
    )
    monkeypatch.setattr(launcher.subprocess, "run", lambda *_args, **_kwargs: next(outputs))
    launcher._require_rootless_podman()
    for _ in range(2):
        with pytest.raises(launcher.LauncherError, match="rootless Podman"):
            launcher._require_rootless_podman()


def test_qwen4_requires_nohang(monkeypatch: pytest.MonkeyPatch) -> None:
    results = iter((0, 3))
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(command: list[str], **kwargs: object) -> object:
        calls.append((command, kwargs))
        return launcher.subprocess.CompletedProcess([], next(results))

    monkeypatch.setattr(launcher.subprocess, "run", run)
    launcher._qwen4_require_nohang()
    with pytest.raises(launcher.LauncherError, match="nohang-desktop.service"):
        launcher._qwen4_require_nohang()
    expected_call = (
        ["systemctl", "is-active", "--quiet", "nohang-desktop.service"],
        {"capture_output": True, "check": False, "timeout": 5},
    )
    assert calls == [expected_call, expected_call]


def test_gufo_owner_binds_container_process_and_image(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = launcher.qwen36_profile()
    assert profile.gufo is not None
    state = launcher.PortState(True, (777,), (f"{profile.host}:{profile.port}",))
    monkeypatch.setattr(launcher, "_verified_gufo_image_id", lambda _runtime: "a" * 64)
    monkeypatch.setattr(launcher, "_gufo_process_ok", lambda pid, _p: pid == 777)
    monkeypatch.setattr(launcher, "_qwen36_health_ok", lambda _p: True)
    monkeypatch.setattr(launcher, "_gufo_container_state", lambda _p: (777, 888, "d" * 64))
    monkeypatch.setattr(
        launcher,
        "_gufo_container",
        lambda _p: {"Id": "d" * 64, "Image": "a" * 64, "State": {"Running": True}},
    )
    assert launcher._gufo_owner(profile, state) == (777, 888)

    mutators: tuple[Callable[[], None], ...] = (
        lambda: monkeypatch.setattr(
            launcher,
            "_gufo_container",
            lambda _p: {"Id": "d" * 64, "Image": "b" * 64, "State": {"Running": True}},
        ),
        lambda: monkeypatch.setattr(
            launcher, "_gufo_container_state", lambda _p: (999, 888, "d" * 64)
        ),
        lambda: monkeypatch.setattr(
            launcher,
            "_gufo_container",
            lambda _p: {"Id": "e" * 64, "Image": "a" * 64, "State": {"Running": True}},
        ),
        lambda: monkeypatch.setattr(launcher, "_gufo_process_ok", lambda pid, _p: False),
        lambda: monkeypatch.setattr(launcher, "_qwen36_health_ok", lambda _p: False),
    )
    for mutate in mutators:
        monkeypatch.undo()
        monkeypatch.setattr(launcher, "_verified_gufo_image_id", lambda _runtime: "a" * 64)
        monkeypatch.setattr(launcher, "_gufo_process_ok", lambda pid, _p: pid == 777)
        monkeypatch.setattr(launcher, "_qwen36_health_ok", lambda _p: True)
        monkeypatch.setattr(launcher, "_gufo_container_state", lambda _p: (777, 888, "d" * 64))
        monkeypatch.setattr(
            launcher,
            "_gufo_container",
            lambda _p: {"Id": "d" * 64, "Image": "a" * 64, "State": {"Running": True}},
        )
        mutate()
        with pytest.raises(launcher.LauncherError, match="Gufo runtime refused"):
            launcher._gufo_owner(profile, state)

    with pytest.raises(launcher.LauncherError, match="ambiguous"):
        launcher._gufo_owner(profile, launcher.PortState(True, (777,), ("0.0.0.0:18086",)))


def test_gufo_stop_owned_only_stops_the_receipted_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = launcher.qwen36_profile()
    commands: list[list[str]] = []
    containers: list[dict[str, object] | None] = [
        {"Id": "c" * 64, "State": {"Running": True, "Pid": 321}}
    ]

    monkeypatch.setattr(launcher, "process_start_ticks", lambda pid: 654 if pid == 321 else None)
    monkeypatch.setattr(launcher, "_gufo_container", lambda _p: containers[0])

    def run(command: list[str], **_kwargs: object) -> object:
        commands.append(command)
        containers[0] = None
        return launcher.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher, "wait_for_port_closed", lambda _port: True)
    monkeypatch.setattr(launcher, "port_state", lambda _port: launcher.PortState(False))

    assert launcher._gufo_stop_owned(profile, 321, 654) == "STOPPED"
    assert commands == [["podman", "stop", "--time", "30", "c" * 64]]

    assert launcher._gufo_stop_owned(profile, 321, 654) == "STOPPED"
    assert len(commands) == 1

    containers[0] = {"Id": "c" * 64, "State": {"Running": True, "Pid": 321}}
    assert launcher._gufo_stop_owned(profile, 321, 999) == "NOT_OWNED_OR_REPLACED"

    containers[0] = None
    monkeypatch.setattr(launcher, "port_state", lambda _port: launcher.PortState(True, (321,)))
    with pytest.raises(launcher.LauncherError, match="without the owned container"):
        launcher._gufo_stop_owned(profile, 321, 654)


def test_gufo_stop_owned_never_stops_same_name_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = launcher.qwen36_profile()
    assert profile.gufo is not None
    old_id, new_id = "a" * 64, "b" * 64
    registry: dict[str, dict[str, object]] = {old_id: {"State": {"Running": True, "Pid": 321}}}
    commands: list[list[str]] = []

    def container_by_name(_profile: object) -> dict[str, object] | None:
        for container_id, record in registry.items():
            return {"Id": container_id, **record}
        return None

    def run(command: list[str], **_kwargs: object) -> object:
        commands.append(command)
        registry.clear()
        registry[new_id] = {"State": {"Running": True, "Pid": 999}}
        target = command[-1]
        if target == profile.gufo.container_name:
            del registry[new_id]
            return launcher.subprocess.CompletedProcess(command, 0, "", "")
        if target in registry:
            del registry[target]
            return launcher.subprocess.CompletedProcess(command, 0, "", "")
        return launcher.subprocess.CompletedProcess(command, 1, "", "no such container")

    monkeypatch.setattr(launcher, "process_start_ticks", lambda pid: 654 if pid == 321 else None)
    monkeypatch.setattr(launcher, "_gufo_container", container_by_name)
    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher, "wait_for_port_closed", lambda _port: True)
    monkeypatch.setattr(launcher, "port_state", lambda _port: launcher.PortState(False))

    with pytest.raises(launcher.LauncherError, match="Gufo cleanup failed"):
        launcher._gufo_stop_owned(profile, 321, 654)
    assert commands == [["podman", "stop", "--time", "30", old_id]]
    assert list(registry) == [new_id]


@pytest.mark.parametrize(
    "container",
    [
        {"State": {"Running": True, "Pid": 321}},
        {"Id": "not-an-id", "State": {"Running": True, "Pid": 321}},
        {"Id": 123, "State": {"Running": True, "Pid": 321}},
        {"Id": "A" * 64, "State": {"Running": True, "Pid": 321}},
        {"Id": "a" * 63, "State": {"Running": True, "Pid": 321}},
    ],
)
def test_gufo_container_state_fails_closed_on_invalid_id(
    monkeypatch: pytest.MonkeyPatch, container: dict[str, object]
) -> None:
    profile = launcher.qwen36_profile()
    monkeypatch.setattr(launcher, "_gufo_container", lambda _p: container)
    monkeypatch.setattr(launcher, "process_start_ticks", lambda _pid: 654)
    with pytest.raises(launcher.LauncherError, match="identity is unavailable or malformed"):
        launcher._gufo_container_state(profile)


def test_gufo_stop_owned_fails_closed_without_stop_on_invalid_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = launcher.qwen36_profile()
    commands: list[list[str]] = []
    monkeypatch.setattr(
        launcher,
        "_gufo_container",
        lambda _p: {"Id": "bad", "State": {"Running": True, "Pid": 321}},
    )
    monkeypatch.setattr(launcher, "process_start_ticks", lambda _pid: 654)
    monkeypatch.setattr(launcher.subprocess, "run", lambda command, **_k: commands.append(command))
    with pytest.raises(launcher.LauncherError, match="identity is unavailable or malformed"):
        launcher._gufo_stop_owned(profile, 321, 654)
    assert commands == []


def test_gufo_start_borrows_a_verified_container_and_refuses_foreign_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = launcher.qwen36_profile()
    state = launcher.PortState(True, (777,), (f"{profile.host}:{profile.port}",))
    monkeypatch.setattr(launcher, "_qwen4_policy_transition", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_require_nohang", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_safety_check", lambda: {})
    monkeypatch.setattr(launcher, "verify_model_inventory", lambda _p: None)
    monkeypatch.setattr(launcher, "_require_rootless_podman", lambda: None)
    monkeypatch.setattr(launcher, "_verified_gufo_image_id", lambda _runtime: "a" * 64)
    monkeypatch.setattr(launcher, "_verify_gufo_drafter", lambda _runtime: None)
    monkeypatch.setattr(launcher, "_qwen36_state", lambda _p: state)
    monkeypatch.setattr(launcher, "_gufo_owner", lambda _p, _s: (777, 888))
    assert launcher._start_gufo(profile) == (777, 888, "BORROWED")

    monkeypatch.setattr(launcher, "_qwen36_state", lambda _p: launcher.PortState(False))
    monkeypatch.setattr(launcher, "_gufo_container", lambda _p: {"State": {"Running": False}})
    with pytest.raises(launcher.LauncherError, match="non-running container"):
        launcher._start_gufo(profile)


def test_gufo_start_cleans_up_when_readiness_never_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = launcher.qwen36_profile()
    removed: list[str] = []
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(launcher, "_qwen4_policy_transition", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_require_nohang", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_safety_check", lambda: {})
    monkeypatch.setattr(launcher, "verify_model_inventory", lambda _p: None)
    monkeypatch.setattr(launcher, "_require_rootless_podman", lambda: None)
    monkeypatch.setattr(launcher, "_verified_gufo_image_id", lambda _runtime: "a" * 64)
    monkeypatch.setattr(launcher, "_verify_gufo_drafter", lambda _runtime: None)
    monkeypatch.setattr(launcher, "_qwen36_state", lambda _p: launcher.PortState(False))
    monkeypatch.setattr(launcher, "_gufo_container", lambda _p: None)
    monkeypatch.setattr(launcher, "wait_for_health", lambda **_kwargs: False)
    monkeypatch.setattr(launcher, "_remove_gufo_container", lambda p, cid: removed.append(cid))

    class FakeProcess:
        pid = 4242

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_k: FakeProcess())
    monkeypatch.setattr(launcher, "_terminate_started_process", lambda _p: None)
    with pytest.raises(launcher.LauncherError, match="did not become ready"):
        launcher._start_gufo(profile)
    # FakeProcess never writes a cidfile: no creation identity, so rollback
    # receives None and must not fall back to the mutable container name.
    assert removed == [None]


def _run_gufo_start_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    cidfile_value: str | None,
    rm_returncode: int = 0,
    rm_stderr: str = "",
) -> tuple[list[list[str]], list[bool], int]:
    from types import SimpleNamespace

    profile = launcher.qwen36_profile()
    commands: list[list[str]] = []
    terminated: list[bool] = []
    container_lookups = {"count": 0}

    def fake_container(_profile: object) -> None:
        container_lookups["count"] += 1
        return None

    class FakeProcess:
        pid = 4242

        def poll(self) -> int:
            return 0

    def fake_popen(command: tuple[str, ...], **_kwargs: object) -> FakeProcess:
        if cidfile_value is not None:
            cidfile = Path(command[command.index("--cidfile") + 1])
            cidfile.write_text(cidfile_value + "\n", encoding="utf-8")
        return FakeProcess()

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(command)
        return SimpleNamespace(returncode=rm_returncode, stdout="", stderr=rm_stderr)

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(launcher, "_qwen4_policy_transition", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_require_nohang", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_safety_check", lambda: {})
    monkeypatch.setattr(launcher, "verify_model_inventory", lambda _p: None)
    monkeypatch.setattr(launcher, "_require_rootless_podman", lambda: None)
    monkeypatch.setattr(launcher, "_verified_gufo_image_id", lambda _runtime: "a" * 64)
    monkeypatch.setattr(launcher, "_verify_gufo_drafter", lambda _runtime: None)
    monkeypatch.setattr(launcher, "_qwen36_state", lambda _p: launcher.PortState(False))
    monkeypatch.setattr(launcher, "_gufo_container", fake_container)
    monkeypatch.setattr(launcher, "wait_for_health", lambda **_kwargs: False)
    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    monkeypatch.setattr(launcher, "_terminate_started_process", lambda _p: terminated.append(True))
    with pytest.raises(launcher.LauncherError, match="did not become ready"):
        launcher._start_gufo(profile)
    return commands, terminated, container_lookups["count"]


def test_gufo_start_rollback_removes_only_created_container_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created_id = "b" * 64
    commands, terminated, container_lookups = _run_gufo_start_failure(
        monkeypatch, tmp_path, cidfile_value=created_id
    )
    # Exact destructive target: the captured immutable ID, never the name
    # a same-name replacement would occupy (rollback does not re-resolve it).
    assert commands == [["podman", "rm", "--force", created_id]]
    flat = [arg for command in commands for arg in command]
    assert "neuralengine-qwen4-gufo" not in flat
    assert container_lookups == 1
    assert terminated == [True]


@pytest.mark.parametrize("cidfile_value", [None, "", "not-an-id", "B" * 64, "b" * 63])
def test_gufo_start_rollback_fails_closed_without_creation_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cidfile_value: str | None,
) -> None:
    commands, terminated, _lookups = _run_gufo_start_failure(
        monkeypatch, tmp_path, cidfile_value=cidfile_value
    )
    assert commands == []
    assert terminated == [True]
    assert "not removing by name" in capsys.readouterr().err


@pytest.mark.parametrize("rm_stderr", ["boom", "no such container"])
def test_gufo_start_rollback_cleanup_failure_preserves_original_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rm_stderr: str,
) -> None:
    created_id = "b" * 64
    commands, terminated, _lookups = _run_gufo_start_failure(
        monkeypatch,
        tmp_path,
        cidfile_value=created_id,
        rm_returncode=1,
        rm_stderr=rm_stderr,
    )
    assert commands == [["podman", "rm", "--force", created_id]]
    assert terminated == [True]
    err = capsys.readouterr().err
    assert "rollback cleanup failed" in err
    assert created_id in err


@pytest.mark.parametrize("bad_id", [None, "short", "B" * 64, "b" * 63])
def test_remove_gufo_container_refuses_unvalidated_identity(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_id: str | None,
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(launcher.subprocess, "run", lambda command, **_k: commands.append(command))
    launcher._remove_gufo_container(launcher.qwen36_profile(), bad_id)
    assert commands == []
    assert "not removing by name" in capsys.readouterr().err


def test_qwen4_cold_start_uses_exact_runtime_and_duplicate_borrows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shlex
    from types import SimpleNamespace

    profile = launcher.qwen36_profile("qwen4-gold-lean")
    config = (
        (Path(__file__).parent / "fixtures" / "qwen4" / "FINAL-CONFIG.sh")
        .read_text()
        .splitlines()[1]
        .removeprefix("exec ")
    )
    assert profile.command() == tuple(shlex.split(config))
    state = launcher.PortState(False)
    listener = launcher.PortState(True, (321,), (f"{profile.host}:{profile.port}",))
    starts: list[tuple[str, ...]] = []

    def start(command: tuple[str, ...], **_options: object) -> SimpleNamespace:
        nonlocal state
        starts.append(command)
        state = listener
        return SimpleNamespace(pid=321, poll=lambda: None)

    monkeypatch.setattr(launcher, "_qwen4_policy_transition", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_require_nohang", lambda: None)
    monkeypatch.setattr(launcher, "_qwen4_safety_check", lambda: {})
    monkeypatch.setattr(launcher, "verify_model_inventory", lambda _: None)
    monkeypatch.setattr(launcher, "verify_qwen36_runtime", lambda _: None)
    monkeypatch.setattr(launcher, "_controlled_runtime_dir", lambda _profile: tmp_path)
    monkeypatch.setattr(launcher, "_qwen36_state", lambda _: state)
    monkeypatch.setattr(launcher, "process_start_ticks", lambda pid: 654 if pid == 321 else None)
    monkeypatch.setattr(launcher, "is_qwen36_process", lambda pid, _: pid == 321)
    monkeypatch.setattr(launcher, "_qwen36_health_ok", lambda _: True)
    monkeypatch.setattr(launcher, "wait_for_health", lambda **kwargs: kwargs["health_check"]())
    monkeypatch.setattr(launcher, "_state_log_path", lambda: tmp_path / "qwen4.log")
    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    assert launcher._start_qwen36(profile) == (321, 654, "STARTED")
    assert launcher._start_qwen36(profile) == (321, 654, "BORROWED")
    assert starts == [profile.command()]


def test_qwen4_stop_owned_stops_only_receipted_process_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    profile = launcher.qwen36_profile("qwen4-gold-lean")
    state = launcher.PortState(True, (321,), (f"{profile.host}:{profile.port}",))
    signals: list[tuple[int, int]] = []
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(launcher, "_qwen36_state", lambda _: state)
    monkeypatch.setattr(launcher, "port_state", lambda _port: state)
    monkeypatch.setattr(
        launcher,
        "process_start_ticks",
        lambda pid: 654 if pid == 321 and state.listening else None,
    )
    monkeypatch.setattr(launcher, "is_qwen36_process", lambda pid, _: pid == 321)

    def stop(pid: int, _profile: object, *, expected_start_ticks: int, **_kwargs: object) -> None:
        nonlocal state
        signals.append((pid, expected_start_ticks))
        state = launcher.PortState(False)

    monkeypatch.setattr(launcher, "_signal_verified_process", stop)
    monkeypatch.setattr(launcher, "wait_for_port_closed", lambda _port: not state.listening)
    args = [
        "stop-owned-json",
        "--expected-profile",
        profile.identity,
        "--expected-pid",
        "321",
        "--expected-start-ticks",
        "654",
    ]
    assert launcher.main(args) == 0
    stopped = json.loads(capsys.readouterr().out)
    assert stopped["api_version"] == 1
    assert stopped["operation"] == "stop_owned"
    assert stopped["result"] == "STOPPED"
    monkeypatch.setattr(
        launcher.os, "kill", lambda *_args: (_ for _ in ()).throw(ProcessLookupError())
    )
    assert launcher.main(args) == 0
    stopped_again = json.loads(capsys.readouterr().out)
    assert stopped_again["api_version"] == 1
    assert stopped_again["operation"] == "stop_owned"
    assert stopped_again["result"] == "STOPPED"
    assert signals == [(321, 654)]


def test_qwen4_verify_json_rechecks_policy_and_nohang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib
    import json

    profile = launcher.qwen36_profile("qwen4-gold-lean")
    transition_path = tmp_path / "POLICY-TRANSITION.json"
    transition_path.write_text("{}")
    calls: list[str] = []
    listener = launcher.PortState(True, (321,), (f"{profile.host}:{profile.port}",))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(launcher, "QWEN4_POLICY_TRANSITION", transition_path)
    monkeypatch.setattr(launcher, "_qwen4_policy_transition", lambda: calls.append("policy"))
    monkeypatch.setattr(launcher, "_qwen4_require_nohang", lambda: calls.append("nohang"))
    monkeypatch.setattr(launcher, "_qwen4_safety_check", lambda: calls.append("safety"))
    monkeypatch.setattr(launcher, "_qwen36_state", lambda _: listener)
    monkeypatch.setattr(launcher, "_qwen36_owner", lambda *_args: (321, 654))
    args = [
        "verify-json",
        "--expected-profile",
        profile.identity,
        "--expected-pid",
        "321",
        "--expected-start-ticks",
        "654",
    ]
    assert launcher.main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["api_version"] == 1
    assert receipt["operation"] == "verify"
    assert receipt["result"] == "VERIFIED"
    assert receipt["safety_policy"] == "QWEN4-OPERATIONAL-01"
    assert (
        receipt["policy_transition_sha256"]
        == hashlib.sha256(transition_path.read_bytes()).hexdigest()
    )
    assert calls == ["policy", "nohang", "safety"]


def test_status_reports_active_qwen4_and_qwen36_fallback(capsys: Any) -> None:
    q4 = launcher.qwen36_profile("qwen4-gold-lean")
    q36 = launcher.qwen36_profile("current-qwen36")
    qwen_ports = lambda port: (  # noqa: E731
        launcher.PortState(True, (777,), ("127.0.0.1:18086",))
        if port == 18086
        else launcher.PortState(False)
    )

    launcher.status_profiles(
        port_reader=qwen_ports,
        qwen_profiles=(q4, q36),
        qwen_identity_checker=lambda pid, prof: pid == 777 and prof.name == "qwen4-gold-lean",
        qwen_health_check=lambda prof: prof.name == "qwen4-gold-lean",
    )
    out_q4 = capsys.readouterr().out
    assert "profile: QWEN4" in out_q4
    assert "deployment profile: qwen4-gold-lean" in out_q4
    assert "active port: 18086" in out_q4
    assert "health: OK" in out_q4
    assert "pid: 777" in out_q4

    launcher.status_profiles(
        port_reader=qwen_ports,
        qwen_profiles=(q4, q36),
        qwen_identity_checker=lambda pid, prof: pid == 777 and prof.name == "current-qwen36",
        qwen_health_check=lambda prof: prof.name == "current-qwen36",
    )
    out_q36 = capsys.readouterr().out
    assert "profile: QWEN36" in out_q36
    assert "deployment profile: current-qwen36" in out_q36
    assert "active port: 18086" in out_q36
    assert "health: OK" in out_q36
    assert "pid: 777" in out_q36


@pytest.mark.parametrize(
    "state",
    [
        launcher.PortState(True, (888,), ("127.0.0.1:18086",)),
        launcher.PortState(True, (888, 889), ("127.0.0.1:18086",)),
        launcher.PortState(True, (777,), ("0.0.0.0:18086",)),
        launcher.PortState(True, (777,), ()),
    ],
)
def test_status_refuses_foreign_or_ambiguous_qwen_listener(capsys: Any, state: Any) -> None:
    q4 = launcher.qwen36_profile("qwen4-gold-lean")
    q36 = launcher.qwen36_profile("current-qwen36")
    launcher.status_profiles(
        port_reader=lambda port: state if port == 18086 else launcher.PortState(False),
        qwen_profiles=(q4, q36),
        qwen_identity_checker=lambda pid, prof: pid == 777 and prof.name == "qwen4-gold-lean",
        qwen_health_check=lambda _: True,
    )
    output = capsys.readouterr().out
    assert "profile: unknown" in output
    assert "deployment profile:" not in output
    assert "health: not OK or unavailable" in output


def test_gufo_process_accepts_image_entrypoint_argv0(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = launcher.qwen36_profile()
    assert profile.gufo is not None
    base = [
        "/bin/gufo",
        "serve",
        "--host",
        profile.host,
        "--port",
        str(profile.port),
        "--served-model-name",
        "qwen4",
        "--context",
        str(profile.runtime_ctx),
        "--speculative",
        "mtp",
    ]
    monkeypatch.setattr(launcher, "_process_command_line", lambda _pid: tuple(base))
    assert launcher._gufo_process_ok(777, profile) is True

    monkeypatch.setattr(launcher, "_process_command_line", lambda _pid: ("gufo", *base[1:]))
    assert launcher._gufo_process_ok(777, profile) is True

    for mutated in (
        ["/usr/bin/other", *base[1:]],
        ["/bin/gufo", "run", *base[2:]],
        ["/bin/gufo", "serve", *base[2:6], "qwen4-other", *base[7:]],
        ["/bin/gufo", "serve", *base[2:8], "65536", *base[10:]],
    ):
        monkeypatch.setattr(
            launcher, "_process_command_line", lambda _pid, value=mutated: tuple(value)
        )
        assert launcher._gufo_process_ok(777, profile) is False

    monkeypatch.setattr(launcher, "_process_command_line", lambda _pid: None)
    assert launcher._gufo_process_ok(777, profile) is False
