from __future__ import annotations

import fcntl
import os
import select
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from neural_engine.core.paths import NeuralPaths
from neural_engine.infrastructure.brain_write_admission import (
    ANCHOR_FILENAME,
    ANCHOR_MODE,
    DEFAULT_ACQUISITION_TIMEOUT,
    BrainAdmissionAnchorError,
    BrainAdmissionBusy,
    BrainAdmissionContextError,
    BrainAdmissionModeError,
    BrainWriteAdmission,
    _validate_anchor_stat,
)

_HOLD_SCRIPT = """
import fcntl
import os
import sys

descriptor = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(descriptor, fcntl.LOCK_EX)
os.write(int(sys.argv[2]), b"1")
os.read(int(sys.argv[3]), 1)
fcntl.flock(descriptor, fcntl.LOCK_UN)
os.close(descriptor)
"""

_DIE_SCRIPT = """
import fcntl
import os
import sys

descriptor = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(descriptor, fcntl.LOCK_EX)
os.write(int(sys.argv[2]), b"1")
os._exit(1)
"""


def _state_home(root: Path) -> Path:
    home = root / "neural-home"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _paths(home: Path) -> NeuralPaths:
    return NeuralPaths("override", str(home), home, lambda _path, _mode: True)


def _await_child_signal(read_fd: int, process: subprocess.Popen[bytes]) -> None:
    ready, _, _ = select.select([read_fd], [], [], 10)
    if ready:
        return
    process.kill()
    _, stderr = process.communicate(timeout=10)
    pytest.fail(f"child did not acquire the anchor: {stderr!r}")


def test_default_timeout_and_mode_attributes(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive")

    assert DEFAULT_ACQUISITION_TIMEOUT == 10.0
    assert lease.mode == "exclusive"
    assert lease.state_home == home.resolve()
    assert lease.anchor_path == home.resolve() / ANCHOR_FILENAME
    assert lease.anchor_path.parent != Path.home()
    assert lease.owner_pid == os.getpid()
    assert not lease.is_active


def test_exclusive_admission_blocks_another_exclusive_lease(tmp_path: Path) -> None:
    home = _state_home(tmp_path)

    with (
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0),
        pytest.raises(BrainAdmissionBusy),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.05),
    ):
        pytest.fail("a second exclusive admission was granted")


def test_shared_admission_is_compatible_with_shared_admission(
    tmp_path: Path,
) -> None:
    home = _state_home(tmp_path)

    with (
        BrainWriteAdmission(_paths(home), mode="shared", timeout=1.0),
        BrainWriteAdmission(_paths(home), mode="shared", timeout=1.0) as other,
    ):
        assert other.is_active


def test_shared_and_exclusive_contend_in_both_directions(tmp_path: Path) -> None:
    home = _state_home(tmp_path)

    with (
        BrainWriteAdmission(_paths(home), mode="shared", timeout=1.0),
        pytest.raises(BrainAdmissionBusy),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.05),
    ):
        pytest.fail("exclusive admission overlapped shared admission")

    with (
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0),
        pytest.raises(BrainAdmissionBusy),
        BrainWriteAdmission(_paths(home), mode="shared", timeout=0.05),
    ):
        pytest.fail("shared admission overlapped exclusive admission")


def test_acquisition_timeout_is_bounded(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    timeout = 0.25

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        started = time.monotonic()
        with (
            pytest.raises(BrainAdmissionBusy) as raised,
            BrainWriteAdmission(_paths(home), mode="exclusive", timeout=timeout),
        ):
            pytest.fail("contended admission was granted")
        elapsed = time.monotonic() - started

    assert raised.value.timeout == timeout
    assert raised.value.anchor_path == home.resolve() / ANCHOR_FILENAME
    assert elapsed >= timeout * 0.9
    assert elapsed < timeout + 2.0


def test_no_flock_attempt_starts_at_or_after_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _state_home(tmp_path)
    attempts: list[tuple[float, int]] = []
    clock = {"now": 1000.0}

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_sleep(seconds: float) -> None:
        clock["now"] += seconds + 0.000001

    real_flock = fcntl.flock

    def recording_flock(descriptor: int, operation: int) -> None:
        if operation & fcntl.LOCK_NB:
            attempts.append((clock["now"], operation))
        real_flock(descriptor, operation)

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        monkeypatch.setattr(
            "neural_engine.infrastructure.brain_write_admission.time.monotonic",
            fake_monotonic,
        )
        monkeypatch.setattr(
            "neural_engine.infrastructure.brain_write_admission.time.sleep",
            fake_sleep,
        )
        monkeypatch.setattr(fcntl, "flock", recording_flock)
        with (
            pytest.raises(BrainAdmissionBusy) as raised,
            BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.05),
        ):
            pytest.fail("contended admission was granted")

    assert raised.value.timeout == 0.05
    assert [moment for moment, _ in attempts] == pytest.approx(
        [1000.0, 1000.005001, 1000.015002, 1000.035003], abs=1e-6
    )
    assert all(moment < 1000.05 for moment, _ in attempts)
    assert {operation for _, operation in attempts} == {fcntl.LOCK_EX | fcntl.LOCK_NB}


def test_zero_timeout_makes_exactly_one_flock_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _state_home(tmp_path)

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.0) as lease:
        assert lease.is_active

    attempts: list[int] = []
    real_flock = fcntl.flock

    def recording_flock(descriptor: int, operation: int) -> None:
        attempts.append(operation)
        real_flock(descriptor, operation)

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        monkeypatch.setattr(fcntl, "flock", recording_flock)
        with (
            pytest.raises(BrainAdmissionBusy) as raised,
            BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.0),
        ):
            pytest.fail("contended zero-timeout admission was granted")
        assert raised.value.timeout == 0.0
        assert attempts == [fcntl.LOCK_EX | fcntl.LOCK_NB]


def test_nested_join_does_not_reacquire_flock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)

    with lease:
        calls: list[tuple[int, int]] = []
        real_flock = fcntl.flock

        def recording(descriptor: int, operation: int) -> None:
            calls.append((descriptor, operation))
            real_flock(descriptor, operation)

        monkeypatch.setattr(fcntl, "flock", recording)

        with lease.nested("shared") as shared:
            assert shared.is_active
            assert shared.mode == "shared"
            assert shared.anchor_path == lease.anchor_path

        with lease.nested("exclusive") as nested_exclusive:
            assert nested_exclusive.is_active
            assert nested_exclusive.mode == "exclusive"

        assert calls == []


def test_shared_owner_cannot_grant_exclusive_join(tmp_path: Path) -> None:
    home = _state_home(tmp_path)

    with (
        BrainWriteAdmission(_paths(home), mode="shared", timeout=1.0) as lease,
        pytest.raises(BrainAdmissionModeError),
    ):
        lease.nested("exclusive")


def test_shared_owner_can_grant_shared_join(tmp_path: Path) -> None:
    home = _state_home(tmp_path)

    with (
        BrainWriteAdmission(_paths(home), mode="shared", timeout=1.0) as lease,
        lease.nested("shared") as joined,
    ):
        assert joined.is_active
        assert joined.mode == "shared"


def test_join_of_a_join_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0) as lease:
        joined = lease.nested("shared")
        with joined, pytest.raises(BrainAdmissionContextError):
            joined.nested("shared")


def test_join_is_revalidated_against_anchor_replacement(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    try:
        joined = lease.nested("shared")
        replacement = home / "replacement"
        replacement.write_bytes(b"")
        os.chmod(replacement, ANCHOR_MODE)
        os.replace(replacement, lease.anchor_path)

        with pytest.raises(BrainAdmissionAnchorError):
            joined.__enter__()
    finally:
        lease.__exit__(None, None, None)


def test_expired_owner_context_cannot_authorize_a_join(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    lease.__exit__(None, None, None)

    with pytest.raises(BrainAdmissionContextError):
        lease.nested("shared")


def test_fabricated_parent_context_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)

    with pytest.raises(BrainAdmissionContextError):
        BrainWriteAdmission(
            _paths(home),
            mode="shared",
            parent=object(),  # type: ignore[arg-type]
        )


def test_parent_context_from_a_foreign_anchor_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    other_home = _state_home(tmp_path / "other")

    with (
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0) as lease,
        pytest.raises(BrainAdmissionContextError),
    ):
        BrainWriteAdmission(_paths(other_home), mode="shared", parent=lease)


def test_joined_context_expires_with_its_owner(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    joined = lease.nested("shared")
    joined.__enter__()

    with pytest.raises(BrainAdmissionContextError):
        lease.__exit__(None, None, None)

    assert not lease.is_active
    assert not joined.is_active

    with pytest.raises(BrainAdmissionContextError):
        joined.__exit__(None, None, None)


def test_double_release_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    lease.__exit__(None, None, None)

    with pytest.raises(BrainAdmissionContextError):
        lease.__exit__(None, None, None)


def test_exception_cleanup_releases_the_anchor(tmp_path: Path) -> None:
    home = _state_home(tmp_path)

    with (
        pytest.raises(RuntimeError),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0),
    ):
        raise RuntimeError("boom")

    anchor = home / ANCHOR_FILENAME
    assert anchor.exists()
    assert stat.S_IMODE(anchor.stat().st_mode) == ANCHOR_MODE

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        pass


def test_release_from_a_foreign_thread_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    errors: list[BaseException] = []

    def probe() -> None:
        try:
            lease.__exit__(None, None, None)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()

    try:
        assert len(errors) == 1
        assert isinstance(errors[0], BrainAdmissionContextError)
        assert lease.is_active
        with (
            pytest.raises(BrainAdmissionBusy),
            BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.05),
        ):
            pytest.fail("foreign-thread release attempt released the owner's admission")
        lease.__exit__(None, None, None)
        assert not lease.is_active
    finally:
        if lease.is_active:
            lease.__exit__(None, None, None)

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        pass


def test_verify_from_a_foreign_thread_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    errors: list[BaseException] = []

    def probe() -> None:
        try:
            lease.verify_anchor()
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()

    try:
        assert len(errors) == 1
        assert isinstance(errors[0], BrainAdmissionContextError)
        assert lease.is_active
    finally:
        lease.__exit__(None, None, None)


def test_is_active_is_false_from_a_foreign_thread(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    joined = lease.nested("shared")
    joined.__enter__()
    observed: dict[str, bool] = {}

    def probe() -> None:
        observed["lease"] = lease.is_active
        observed["joined"] = joined.is_active

    try:
        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        assert observed == {"lease": False, "joined": False}
        assert lease.is_active
        assert joined.is_active
    finally:
        if joined.is_active:
            joined.__exit__(None, None, None)
        if lease.is_active:
            lease.__exit__(None, None, None)


def test_anchor_mode_is_0600_even_with_a_restrictive_umask(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    anchor = home / ANCHOR_FILENAME
    previous = os.umask(0o277)
    try:
        with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
            assert stat.S_IMODE(anchor.stat().st_mode) == ANCHOR_MODE
    finally:
        os.umask(previous)

    assert stat.S_IMODE(anchor.stat().st_mode) == ANCHOR_MODE


def test_repeated_admission_against_existing_anchor_skips_atomic_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _state_home(tmp_path)
    anchor = home / ANCHOR_FILENAME

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        pass
    identity_before = (anchor.stat().st_dev, anchor.stat().st_ino)

    publication_calls: list[str] = []
    real_link = os.link
    real_fchmod = os.fchmod

    def failing_create_anchor_atomically(path: Path, flags: int) -> int | None:
        publication_calls.append("create_atomically")
        raise AssertionError("existing anchor must not be republished")

    def recording_link(source: str | Path, target: str | Path) -> None:
        publication_calls.append("link")
        real_link(source, target)

    def recording_fchmod(descriptor: int, mode: int) -> None:
        publication_calls.append("fchmod")
        real_fchmod(descriptor, mode)

    def recording_fsync_directory(path: Path) -> None:
        publication_calls.append("fsync_directory")

    monkeypatch.setattr(
        "neural_engine.infrastructure.brain_write_admission._create_anchor_atomically",
        failing_create_anchor_atomically,
    )
    monkeypatch.setattr(os, "link", recording_link)
    monkeypatch.setattr(os, "fchmod", recording_fchmod)
    monkeypatch.setattr(
        "neural_engine.infrastructure.brain_write_admission.fsync_directory",
        recording_fsync_directory,
    )

    for _ in range(2):
        with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
            assert stat.S_IMODE(anchor.stat().st_mode) == ANCHOR_MODE

    assert publication_calls == []
    assert (anchor.stat().st_dev, anchor.stat().st_ino) == identity_before
    assert [path.name for path in home.iterdir()] == [ANCHOR_FILENAME]


def test_failed_temporary_cleanup_closes_descriptor_and_preserves_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _state_home(tmp_path)
    anchor = home / ANCHOR_FILENAME
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)

    temporary_descriptors: list[int] = []
    closed_descriptors: list[int] = []
    temporary_unlink_calls: list[Path] = []
    real_open = os.open
    real_close = os.close
    real_unlink = os.unlink

    def recording_open(
        path: str | Path,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd is None:
            descriptor = real_open(path, flags, mode)
        else:
            descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
        if flags & os.O_CREAT and ".tmp-" in str(path):
            temporary_descriptors.append(descriptor)
        return descriptor

    def recording_close(descriptor: int) -> None:
        closed_descriptors.append(descriptor)
        real_close(descriptor)

    def failing_unlink(path: str | Path, *, dir_fd: int | None = None) -> None:
        if ".tmp-" in str(path):
            temporary_unlink_calls.append(Path(path))
            raise PermissionError("injected temporary cleanup failure")
        if dir_fd is None:
            real_unlink(path)
        else:
            real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "close", recording_close)
    monkeypatch.setattr(os, "unlink", failing_unlink)

    with pytest.raises(PermissionError, match="injected temporary cleanup failure"), lease:
        pytest.fail("admission was granted despite temporary cleanup failure")

    assert len(temporary_descriptors) == 1
    temporary_descriptor = temporary_descriptors[0]
    assert closed_descriptors.count(temporary_descriptor) == 1
    with pytest.raises(OSError):
        os.fstat(temporary_descriptor)
    assert not lease.is_active
    assert anchor.exists()
    assert stat.S_IMODE(anchor.stat().st_mode) == ANCHOR_MODE
    orphans = [path for path in home.iterdir() if ".tmp-" in path.name]
    assert len(orphans) == 1
    assert temporary_unlink_calls == orphans
    assert orphans[0].stat().st_ino == anchor.stat().st_ino


def test_concurrent_first_open_with_restrictive_umask(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    outcomes: list[str] = []
    release_winner = threading.Event()
    start = threading.Barrier(9)

    def contender() -> None:
        try:
            start.wait(timeout=10)
            with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=2.0):
                outcomes.append("entered")
                release_winner.wait(timeout=10)
        except BrainAdmissionBusy:
            outcomes.append("busy")
        except BaseException as error:
            outcomes.append(f"error:{type(error).__name__}")

    threads = [threading.Thread(target=contender) for _ in range(8)]
    previous = os.umask(0o777)
    try:
        for thread in threads:
            thread.start()
        start.wait(timeout=10)
        deadline = time.monotonic() + 10.0
        while outcomes.count("busy") < 7 and time.monotonic() < deadline:
            time.sleep(0.01)
        release_winner.set()
        for thread in threads:
            thread.join(timeout=10)
    finally:
        release_winner.set()
        os.umask(previous)
        for thread in threads:
            thread.join(timeout=10)

    assert outcomes.count("entered") == 1, outcomes
    assert outcomes.count("busy") == 7, outcomes
    assert [outcome for outcome in outcomes if outcome.startswith("error:")] == []
    anchor = home / ANCHOR_FILENAME
    assert stat.S_IMODE(anchor.stat().st_mode) == ANCHOR_MODE
    assert sorted(path.name for path in home.iterdir()) == [ANCHOR_FILENAME]


def test_admission_does_not_require_brain_metadata_and_does_not_mutate_it(
    tmp_path: Path,
) -> None:
    home = _state_home(tmp_path)
    unrelated = home / "notes.txt"
    unrelated.write_text("preserved\n", encoding="utf-8")
    before = sorted(path.relative_to(home) for path in home.rglob("*"))

    with BrainWriteAdmission(Path(home), mode="exclusive", timeout=1.0):
        assert not (home / "brain").exists()

    after = sorted(path.relative_to(home) for path in home.rglob("*"))
    assert set(after) - set(before) == {Path(ANCHOR_FILENAME)}
    assert not (home / "brain").exists()
    assert not (home / "brain-trust-metadata.json").exists()
    assert unrelated.read_text(encoding="utf-8") == "preserved\n"


def test_admission_does_not_mutate_existing_brain_records_or_metadata(
    tmp_path: Path,
) -> None:
    home = _state_home(tmp_path)
    knowledge = home / "brain" / "knowledge"
    knowledge.mkdir(parents=True)
    record = knowledge / "record.json"
    record.write_bytes(b'{"id": "record"}')
    metadata = home / "brain" / "brain-trust-metadata.json"
    metadata.write_bytes(b'{"generation": 1}')
    before = {path: path.read_bytes() for path in (record, metadata)}

    with BrainWriteAdmission(home, mode="exclusive", timeout=1.0):
        pass

    for path, content in before.items():
        assert path.read_bytes() == content


def test_anchor_symlink_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    target = tmp_path / "target"
    target.write_bytes(b"")
    (home / ANCHOR_FILENAME).symlink_to(target)

    with (
        pytest.raises(BrainAdmissionAnchorError),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.1),
    ):
        pytest.fail("symlink anchor was accepted")


def test_anchor_directory_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    (home / ANCHOR_FILENAME).mkdir()

    with (
        pytest.raises(BrainAdmissionAnchorError),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.1),
    ):
        pytest.fail("directory anchor was accepted")


def test_anchor_fifo_is_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    os.mkfifo(home / ANCHOR_FILENAME)

    with (
        pytest.raises(BrainAdmissionAnchorError),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.1),
    ):
        pytest.fail("fifo anchor was accepted")


def test_unsafe_anchor_permissions_are_rejected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    anchor = home / ANCHOR_FILENAME

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        pass
    os.chmod(anchor, 0o640)

    with (
        pytest.raises(BrainAdmissionAnchorError),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.1),
    ):
        pytest.fail("group-readable anchor was accepted")

    os.chmod(anchor, 0o400)

    with (
        pytest.raises(BrainAdmissionAnchorError),
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.1),
    ):
        pytest.fail("write-protected anchor was accepted")


def test_unsafe_anchor_ownership_is_rejected(tmp_path: Path) -> None:
    foreign_owner = os.geteuid() + 1
    descriptor_stat = os.stat_result(
        (stat.S_IFREG | ANCHOR_MODE, 1, 1, 1, foreign_owner, 0, 0, 0, 0, 0)
    )

    with pytest.raises(BrainAdmissionAnchorError):
        _validate_anchor_stat(descriptor_stat, tmp_path / ANCHOR_FILENAME)


def test_anchor_replacement_is_detected(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    try:
        replacement = home / "replacement"
        replacement.write_bytes(b"")
        os.chmod(replacement, ANCHOR_MODE)
        os.replace(replacement, lease.anchor_path)

        with pytest.raises(BrainAdmissionAnchorError):
            lease.verify_anchor()
    finally:
        lease.__exit__(None, None, None)

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0):
        pass


def test_equivalent_path_aliases_share_the_same_anchor(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(home, target_is_directory=True)
    indirect = home / ".." / home.name

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0) as lease:
        assert BrainWriteAdmission(alias, mode="shared").anchor_path == (lease.anchor_path)
        with (
            pytest.raises(BrainAdmissionBusy),
            BrainWriteAdmission(alias, mode="exclusive", timeout=0.05),
        ):
            pytest.fail("symlinked alias bypassed the anchor")
        with (
            pytest.raises(BrainAdmissionBusy),
            BrainWriteAdmission(indirect, mode="exclusive", timeout=0.05),
        ):
            pytest.fail("non-normalised alias bypassed the anchor")


def test_real_subprocess_excludes_and_releases_admission(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    anchor = home / ANCHOR_FILENAME
    ready_read, ready_write = os.pipe()
    release_read, release_write = os.pipe()
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _HOLD_SCRIPT,
            str(anchor),
            str(ready_write),
            str(release_read),
        ],
        pass_fds=(ready_write, release_read),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    os.close(ready_write)
    os.close(release_read)
    try:
        _await_child_signal(ready_read, process)
        assert os.read(ready_read, 1) == b"1"

        with (
            pytest.raises(BrainAdmissionBusy),
            BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.2),
        ):
            pytest.fail("subprocess exclusion was bypassed")

        os.write(release_write, b"1")
        assert process.wait(timeout=20) == 0
    finally:
        os.close(ready_read)
        os.close(release_write)
        if process.poll() is None:
            process.kill()
            process.wait(timeout=20)

    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=2.0):
        pass


def test_process_death_releases_admission(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    anchor = home / ANCHOR_FILENAME
    ready_read, ready_write = os.pipe()
    process = subprocess.Popen(
        [sys.executable, "-c", _DIE_SCRIPT, str(anchor), str(ready_write)],
        pass_fds=(ready_write,),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    os.close(ready_write)
    try:
        _await_child_signal(ready_read, process)
        assert os.read(ready_read, 1) == b"1"
        status = process.wait(timeout=20)
    finally:
        os.close(ready_read)
        if process.poll() is None:
            process.kill()
            process.wait(timeout=20)

    assert status == 1
    with BrainWriteAdmission(_paths(home), mode="exclusive", timeout=2.0):
        pass


def test_inherited_admission_is_rejected_after_fork(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    try:
        pid = os.fork()
        if pid == 0:
            try:
                lease.verify_anchor()
            except BrainAdmissionContextError:
                pass
            else:
                os._exit(2)
            lease.__exit__(None, None, None)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        with (
            pytest.raises(BrainAdmissionBusy),
            BrainWriteAdmission(_paths(home), mode="exclusive", timeout=0.15),
        ):
            pytest.fail("forked child released or weakened the parent's lock")
        assert lease.is_active
    finally:
        lease.__exit__(None, None, None)


def test_is_active_is_false_for_inherited_contexts_after_fork(tmp_path: Path) -> None:
    home = _state_home(tmp_path)
    lease = BrainWriteAdmission(_paths(home), mode="exclusive", timeout=1.0)
    lease.__enter__()
    joined = lease.nested("shared")
    joined.__enter__()
    try:
        pid = os.fork()
        if pid == 0:
            if lease.is_active or joined.is_active:
                os._exit(2)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert lease.is_active
        assert joined.is_active
    finally:
        if joined.is_active:
            joined.__exit__(None, None, None)
        if lease.is_active:
            lease.__exit__(None, None, None)


@pytest.mark.parametrize("timeout", [-1.0, float("nan"), float("inf")])
def test_invalid_timeouts_are_rejected(tmp_path: Path, timeout: float) -> None:
    home = _state_home(tmp_path)

    with pytest.raises(ValueError):
        BrainWriteAdmission(_paths(home), mode="exclusive", timeout=timeout)


def test_relative_state_home_is_rejected() -> None:
    with pytest.raises(BrainAdmissionAnchorError):
        BrainWriteAdmission(Path("relative-home"), mode="exclusive")


def test_missing_state_home_is_rejected(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    with pytest.raises(BrainAdmissionAnchorError):
        BrainWriteAdmission(missing, mode="exclusive")


def test_operating_system_user_home_is_rejected() -> None:
    with pytest.raises(BrainAdmissionAnchorError):
        BrainWriteAdmission(Path.home(), mode="exclusive")
