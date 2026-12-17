from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol

from neural_engine.application.brain_trust_adoption import (
    AdoptionPlan,
    AdoptionResult,
    PreparedAdoption,
)
from neural_engine.ports.brain_write_scope import BrainWriteLease


class BrainTrustAdoptionCoordinator(Protocol):
    """Application-facing port for bounded local Brain adoption."""

    def plan(self, backup_evidence: Path | None = None) -> AdoptionPlan:
        """Return read-only eligibility evidence and blockers."""

    def prepare(self, backup_evidence: Path | None = None) -> PreparedAdoption:
        """Run final preflight and generate an in-memory identity-bound plan."""

    def admit(
        self, owner: BrainWriteLease | None = None
    ) -> AbstractContextManager[BrainWriteLease]: ...

    def execute(
        self, prepared: PreparedAdoption, confirmation: str, *, owner: BrainWriteLease | None = None
    ) -> AdoptionResult:
        """Revalidate and execute A1-A6 after exact authorization."""

    def recover(self, authorization: str) -> AdoptionResult:
        """Continue only a valid persisted S1/S2 adoption suffix."""
