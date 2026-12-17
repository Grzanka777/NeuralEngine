from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar
from uuid import UUID

from neural_engine.core.brain_trust import TargetAction
from neural_engine.ports.brain_write_scope import BrainWriteLease, uncoordinated_write

RecordT = TypeVar("RecordT", contravariant=True)


@dataclass(frozen=True, slots=True)
class ControlledMutationTarget:
    """One exact durable target prepared for a controlled Brain mutation."""

    relative_path: str
    action: TargetAction
    after_bytes: bytes | None
    publish: Callable[[], None]
    before_sha256: str | None = None


class ControlledCreateWriter(Protocol[RecordT]):
    """Prepare one validated single-record CREATE without publishing it."""

    def controlled_create_target(self, record: RecordT) -> ControlledMutationTarget: ...


class ControlledReplaceWriter(Protocol[RecordT]):
    """Prepare one validated single-record REPLACE without publishing it."""

    def controlled_replace_target(
        self,
        current: RecordT,
        replacement: RecordT,
    ) -> ControlledMutationTarget: ...


class BrainTrustMutationCoordinator(Protocol):
    """Application-facing port for one controlled Brain mutation."""

    def admit(
        self, owner: BrainWriteLease | None = None
    ) -> AbstractContextManager[BrainWriteLease]: ...

    def execute(
        self, target: ControlledMutationTarget, *, owner: BrainWriteLease | None = None
    ) -> None:
        """Execute one ordinary mutation using the frozen trust ordering."""


def controlled_write(
    coordinator: BrainTrustMutationCoordinator | None, owner: BrainWriteLease | None
) -> AbstractContextManager[BrainWriteLease | None]:
    return uncoordinated_write(owner) if coordinator is None else coordinator.admit(owner)


class BrainTrustRecoveryCoordinator(Protocol):
    """Application-facing port for the explicit bounded recovery command."""

    def recover_pending_knowledge_create(self) -> UUID:
        """Complete only a valid pending supported single-record CREATE suffix."""


WriteBytes = Callable[[Path, bytes], None]
