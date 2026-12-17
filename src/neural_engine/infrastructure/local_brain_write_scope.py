"""Compose Brain write admission with application mutation errors."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from neural_engine.application.brain_trust_transition import BrainTrustAdmissionError
from neural_engine.core.paths import NeuralPaths
from neural_engine.infrastructure.brain_write_admission import (
    BrainAdmissionAnchorError,
    BrainAdmissionError,
    BrainWriteAdmission,
)
from neural_engine.ports.brain_write_scope import BrainWriteLease


def _production_anchor() -> Path:
    return _validated_provisioned_anchor(Path("/var/lib/neuralengine/admission"))


def _validated_provisioned_anchor(directory: Path) -> Path:
    try:
        for parent in (*reversed(directory.parents), directory):
            metadata = parent.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or (metadata.st_uid, metadata.st_gid) != (0, 0)
                or metadata.st_mode & 0o022
                or (parent == directory and stat.S_IMODE(metadata.st_mode) != 0o755)
            ):
                raise BrainAdmissionAnchorError(f"Unsafe Brain admission directory: {parent}.")
        anchor = directory / f"{os.geteuid()}.lock"
        metadata = anchor.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink != 1
        ):
            raise BrainAdmissionAnchorError(f"Unsafe Brain admission anchor: {anchor}.")
    except OSError as error:
        raise BrainAdmissionAnchorError("Cannot establish the provisioned Brain lock.") from error
    return anchor


@contextmanager
def local_brain_write(
    paths: NeuralPaths, owner: BrainWriteLease | None = None
) -> Iterator[BrainWriteAdmission]:
    try:
        if owner is not None and not isinstance(owner, BrainWriteAdmission):
            raise BrainAdmissionError("The write lease is not a local Brain admission.")
        with BrainWriteAdmission(
            paths, mode="exclusive", parent=owner, _anchor_path=_production_anchor()
        ) as lease:
            yield lease if owner is None else owner
    except BrainAdmissionError as error:
        raise BrainTrustAdmissionError(str(error)) from error
