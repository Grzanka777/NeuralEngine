import os
import runpy
import stat
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from neural_engine.application.brain_trust_transition import BrainTrustAdmissionError
from neural_engine.core.paths import resolve_neural_paths
from neural_engine.infrastructure import local_brain_write_scope
from neural_engine.infrastructure.brain_write_admission import BrainAdmissionAnchorError

production_anchor = local_brain_write_scope._production_anchor


def pretend_root_parents(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    lstat = Path.lstat
    parents = {*directory.parents, directory}

    def synthetic_stat(path: Path) -> os.stat_result:
        metadata = lstat(path)
        if path not in parents:
            return metadata
        values = list(metadata)
        values[0] = stat.S_IFMT(metadata.st_mode) | 0o755
        values[4:6] = [0, 0]
        return os.stat_result(values)

    monkeypatch.setattr(Path, "lstat", synthetic_stat)


@pytest.mark.parametrize("kind", ["missing", "inaccessible", "unsafe", "symlink", "parent-symlink"])
def test_provisioned_anchor_rejects_bad_state(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "admission"
    if kind == "parent-symlink":
        directory.symlink_to(tmp_path, target_is_directory=True)
    else:
        directory.mkdir()
    anchor = directory / f"{os.geteuid()}.lock"
    if kind == "unsafe":
        anchor.touch(mode=0o644)
        anchor.chmod(0o644)
    elif kind == "symlink":
        anchor.symlink_to(tmp_path / "missing")
    elif kind == "inaccessible":
        lstat = Path.lstat

        def denied(path: Path) -> os.stat_result:
            if path == anchor:
                raise PermissionError(path)
            return lstat(path)

        monkeypatch.setattr(Path, "lstat", denied)

    pretend_root_parents(monkeypatch, directory)
    with pytest.raises(BrainAdmissionAnchorError):
        local_brain_write_scope._validated_provisioned_anchor(directory)


def test_missing_provisioned_anchor_is_never_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    anchor = tmp_path / "missing.lock"
    monkeypatch.setattr(local_brain_write_scope, "_production_anchor", lambda: anchor)
    paths = resolve_neural_paths(environ={"NEURAL_HOME": str(tmp_path)})
    with pytest.raises(BrainTrustAdmissionError), local_brain_write_scope.local_brain_write(paths):
        pytest.fail("missing anchor allowed entry")
    assert not anchor.exists()


@pytest.fixture
def provisioner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Callable[[int], Path], Path, int]:
    script = Path(__file__).resolve().parents[1] / "scripts/provision-brain-admission.py"
    provision = cast(Callable[[int], Path], runpy.run_path(str(script))["provision"])
    directory = tmp_path / "neuralengine" / "admission"
    monkeypatch.setitem(provision.__globals__, "DIRECTORY", directory)
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda *args: None)
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    pretend_root_parents(monkeypatch, directory)
    return provision, directory, uid


def test_provisioning_preserves_inode_and_rejects_invalid_existing_anchor(
    provisioner: tuple[Callable[[int], Path], Path, int],
) -> None:
    provision, _, uid = provisioner
    anchor = provision(uid)
    identity = (anchor.stat().st_dev, anchor.stat().st_ino)
    assert provision(uid) == anchor
    assert (anchor.stat().st_dev, anchor.stat().st_ino) == identity
    anchor.chmod(0o644)
    with pytest.raises(ValueError, match="Unsafe existing anchor"):
        provision(uid)
    assert (anchor.stat().st_dev, anchor.stat().st_ino) == identity
    assert stat.S_IMODE(anchor.stat().st_mode) == 0o644


def test_provisioning_sync_order_and_single_link(
    provisioner: tuple[Callable[[int], Path], Path, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    provision, directory, uid = provisioner
    anchor = directory / f"{uid}.lock"
    real_sync = os.fsync
    events: list[tuple[str, bool]] = []

    def sync(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        events.append((path.name, anchor.exists()))
        real_sync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    assert provision(uid) == anchor
    assert events[:4] == [
        (directory.parent.name, False),
        (directory.parent.parent.name, False),
        (directory.name, False),
        (directory.parent.name, False),
    ]
    assert len(events) == 6
    assert events[4][0].startswith(f".{uid}.lock.tmp-")
    assert not events[4][1]
    assert events[5] == (directory.name, True)
    metadata = anchor.lstat()
    assert stat.S_ISREG(metadata.st_mode)
    assert metadata.st_uid == uid
    assert stat.S_IMODE(metadata.st_mode) == 0o600
    assert metadata.st_nlink == 1
    assert list(directory.iterdir()) == [anchor]


def test_provisioning_publication_race_preserves_winner(
    provisioner: tuple[Callable[[int], Path], Path, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    provision, directory, uid = provisioner
    publish = provision.__globals__["publish_anchor"]
    winner: list[int] = []

    def interleave(temporary: Path, anchor: Path) -> None:
        with monkeypatch.context() as patch:
            patch.setitem(provision.__globals__, "publish_anchor", publish)
            provision(uid)
            winner.append(anchor.stat().st_ino)
        assert temporary.exists()
        publish(temporary, anchor)

    monkeypatch.setitem(provision.__globals__, "publish_anchor", interleave)
    anchor = provision(uid)
    assert anchor.stat().st_ino == winner[0]
    assert anchor.stat().st_nlink == 1
    assert list(directory.iterdir()) == [anchor]


@pytest.mark.parametrize("published", [False, True])
def test_provisioning_retry_after_failed_sync(
    published: bool,
    provisioner: tuple[Callable[[int], Path], Path, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provision, directory, uid = provisioner
    anchor = directory / f"{uid}.lock"
    real_sync = os.fsync

    def fail_sync(fd: int) -> None:
        target = anchor.exists() if published else stat.S_ISREG(os.fstat(fd).st_mode)
        if target:
            raise OSError("injected sync failure")
        real_sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError, match="injected sync failure"):
            provision(uid)
    assert anchor.exists() is published
    assert list(directory.iterdir()) == ([anchor] if published else [])
    identity = anchor.stat().st_ino if published else None
    orphan = directory / f".{uid}.lock.tmp-interrupted"
    orphan.write_bytes(b"untouched")
    assert provision(uid) == anchor
    if identity is not None:
        assert anchor.stat().st_ino == identity
    assert anchor.stat().st_nlink == 1
    assert orphan.read_bytes() == b"untouched"


def test_fixed_anchor_ignores_path_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        local_brain_write_scope,
        "_validated_provisioned_anchor",
        lambda directory: directory / f"{os.geteuid()}.lock",
    )
    expected = Path("/var/lib/neuralengine/admission") / f"{os.geteuid()}.lock"
    for variable in ("HOME", "XDG_RUNTIME_DIR", "XDG_STATE_HOME", "NEURAL_HOME"):
        monkeypatch.setenv(variable, str(tmp_path / variable))
        assert production_anchor() == expected
    monkeypatch.chdir(tmp_path)
    assert production_anchor() == expected


def test_nested_owner_cannot_be_reused_for_another_brain(tmp_path: Path) -> None:
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    original_paths = resolve_neural_paths(environ={"NEURAL_HOME": str(tmp_path)})
    other_paths = resolve_neural_paths(environ={"NEURAL_HOME": str(alternate)})
    with local_brain_write_scope.local_brain_write(original_paths) as owner:
        with local_brain_write_scope.local_brain_write(original_paths, owner) as nested:
            assert nested is owner
        with (
            pytest.raises(BrainTrustAdmissionError),
            local_brain_write_scope.local_brain_write(other_paths, owner),
        ):
            pytest.fail("cross-home owner was accepted")
