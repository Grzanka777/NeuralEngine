from __future__ import annotations

from uuid import UUID

from neural_engine.application.brain_trust_inspector import BrainTrustState


class BrainTrustMutationError(Exception):
    """Base error for a controlled Brain mutation."""


class BrainTrustAdmissionError(BrainTrustMutationError):
    """Raised when admission for the selected Brain cannot be established."""


class BrainTrustMutationNotPermittedError(BrainTrustMutationError):
    """Raised when the current Brain is not eligible for ordinary mutation."""

    def __init__(self, state: BrainTrustState, reasons: tuple[str, ...]) -> None:
        self.state = state
        self.reasons = reasons
        detail = "; ".join(reasons) if reasons else "no classification details"
        super().__init__(f"Controlled Brain mutation is not permitted in state {state}: {detail}.")


class BrainTrustStalePreimageError(BrainTrustMutationError):
    """Raised when a REPLACE target no longer matches its recorded preimage."""

    def __init__(self, relative_path: str, expected_sha256: str, actual_sha256: str | None) -> None:
        self.relative_path = relative_path
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        actual = actual_sha256 or "MISSING"
        super().__init__(
            "Controlled Brain replacement rejected stale preimage for "
            f"{relative_path}: expected {expected_sha256}, observed {actual}."
        )


class BrainTrustMutationPreparationError(BrainTrustMutationError):
    """Raised when a controlled mutation target cannot be prepared safely."""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"Controlled Brain mutation target is invalid: {detail}.")


class BrainTrustTransitionExecutionError(BrainTrustMutationError):
    """Raised when a controlled transition fails and its state must be inspected."""

    def __init__(self, transition_id: UUID, cause: Exception) -> None:
        self.transition_id = transition_id
        self.cause = cause
        super().__init__(
            f"Controlled Brain transition {transition_id} failed; durable state may be advanced."
        )


class BrainTrustRecoveryError(BrainTrustMutationError):
    """Base error for explicit bounded recovery of a pending transition."""


class BrainTrustNoRecoverableTransitionError(BrainTrustRecoveryError):
    """Raised when no pending transition is available for explicit recovery."""

    def __init__(self) -> None:
        super().__init__("No recoverable pending Brain transition is present.")


class BrainTrustUnsupportedRecoveryError(BrainTrustRecoveryError):
    """Raised when a pending transition is outside the bounded recovery slice."""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"Pending Brain transition is unsupported for bounded recovery: {detail}.")


class BrainTrustUnsafeRecoveryError(BrainTrustRecoveryError):
    """Raised when pending evidence is malformed, ambiguous, or unsafe."""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"Pending Brain transition is unsafe to recover: {detail}.")


class BrainTrustRecoveryExecutionError(BrainTrustRecoveryError):
    """Raised when an explicit recovery suffix fails during durable execution."""

    def __init__(self, transition_id: UUID, cause: Exception) -> None:
        self.transition_id = transition_id
        self.cause = cause
        super().__init__(
            f"Brain transition recovery {transition_id} failed; durable state may be advanced."
        )
