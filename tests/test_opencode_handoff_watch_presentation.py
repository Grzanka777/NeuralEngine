"""Branch-complete tests for the OpenCode handoff-watch presentation renderer."""

import pytest

from neural_engine.application.opencode_context_pressure import assess_context_pressure
from neural_engine.application.opencode_handoff_watch_presentation import (
    render_opencode_handoff_watch,
)
from neural_engine.application.opencode_handoff_watch_service import (
    OpencodeHandoffWatchReport,
)
from neural_engine.domain.opencode_context import (
    ContextPressure,
    ContextPressureLevel,
    ContextSourceQuality,
    OpencodeContextObservation,
)


def observation(
    *,
    tokens: int | None,
    quality: ContextSourceQuality = ContextSourceQuality.EXACT,
    session_id: str | None = "ses_fixture",
    uncertainty: str | None = None,
) -> OpencodeContextObservation:
    return OpencodeContextObservation(
        session_id=session_id,
        current_tokens=tokens,
        context_limit=32_768,
        source_quality=quality,
        source_description="synthetic OpenCode fixture",
        uncertainty=uncertainty,
    )


def report_for(
    *,
    tokens: int | None,
    quality: ContextSourceQuality = ContextSourceQuality.EXACT,
    session_id: str | None = "ses_fixture",
    uncertainty: str | None = None,
) -> OpencodeHandoffWatchReport:
    value = observation(
        tokens=tokens, quality=quality, session_id=session_id, uncertainty=uncertainty
    )
    return OpencodeHandoffWatchReport(
        observation=value,
        pressure=assess_context_pressure(
            value.current_tokens, value.context_limit, value.source_quality
        ),
    )


def test_renders_unavailable_context_when_tokens_missing() -> None:
    rendered = render_opencode_handoff_watch(report_for(tokens=None))

    assert "context: unavailable / 32768" in rendered
    assert "~" not in rendered


def test_renders_estimated_context_with_tilde() -> None:
    rendered = render_opencode_handoff_watch(
        report_for(tokens=25_240, quality=ContextSourceQuality.ESTIMATED)
    )

    assert "context: ~25240 / 32768" in rendered


def test_renders_exact_context_without_tilde() -> None:
    rendered = render_opencode_handoff_watch(
        report_for(tokens=25_240, quality=ContextSourceQuality.EXACT)
    )

    assert "context: 25240 / 32768" in rendered
    assert "~" not in rendered


@pytest.mark.parametrize("session_id", [None, ""])
def test_renders_unavailable_session_when_missing(session_id: str | None) -> None:
    rendered = render_opencode_handoff_watch(report_for(tokens=25_240, session_id=session_id))

    assert "session: unavailable" in rendered


def test_renders_remaining_line_when_present() -> None:
    rendered = render_opencode_handoff_watch(report_for(tokens=25_240))

    assert "remaining: 7528" in rendered


def test_omits_remaining_line_when_remaining_is_none() -> None:
    value = observation(tokens=25_240)
    pressure = ContextPressure(
        level=ContextPressureLevel.HANDOFF,
        remaining_tokens=None,
        ratio=None,
        recommendation="prepare verified fresh-session handoff",
    )

    rendered = render_opencode_handoff_watch(
        OpencodeHandoffWatchReport(observation=value, pressure=pressure)
    )

    assert "remaining:" not in rendered


def test_omits_uncertainty_line_when_absent() -> None:
    rendered = render_opencode_handoff_watch(report_for(tokens=25_240, uncertainty=None))

    assert "uncertainty:" not in rendered


def test_renders_uncertainty_line_verbatim_when_present() -> None:
    note = "estimate from latest completed response"
    rendered = render_opencode_handoff_watch(
        report_for(tokens=25_240, quality=ContextSourceQuality.ESTIMATED, uncertainty=note)
    )

    assert f"uncertainty: {note}" in rendered


def test_renders_canonical_full_report() -> None:
    rendered = render_opencode_handoff_watch(report_for(tokens=25_240))

    expected = "\n".join(
        [
            "OPENCODE CONTEXT WATCH",
            "session: ses_fixture",
            "context: 25240 / 32768",
            "source: EXACT (synthetic OpenCode fixture)",
            "remaining: 7528",
            "pressure: HANDOFF",
            "recommendation: prepare verified fresh-session handoff",
        ]
    )

    assert rendered == expected
    assert not rendered.endswith("\n")
