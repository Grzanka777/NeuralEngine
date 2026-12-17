"""Explicit application boundary for an exclusive Brain write lease."""

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Protocol


class BrainWriteLease(Protocol):
    def verify_anchor(self) -> None: ...


WriteScope = Callable[[BrainWriteLease | None], AbstractContextManager[BrainWriteLease | None]]


def uncoordinated_write(owner: BrainWriteLease | None) -> AbstractContextManager[None]:
    """Allow standalone services without a configured local Brain."""
    if owner is not None:
        raise ValueError("A write lease requires a configured Brain coordinator.")
    return nullcontext()
