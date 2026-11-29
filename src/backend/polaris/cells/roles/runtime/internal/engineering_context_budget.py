"""Adaptive context budget governor for long-running engineering runs."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from typing import Any

from polaris.cells.roles.runtime.public.contracts.engineering_run import RunLimits

_MIN_FOLD_WINDOW = 6
_DEFAULT_FOLD_WINDOW = 24


def _default_window() -> int:
    return max(
        _MIN_FOLD_WINDOW,
        int(os.environ.get("KERNELONE_CONTEXTOS_INACTIVE_FOLD_ACTIVITIES", str(_DEFAULT_FOLD_WINDOW))),
    )


def _acceptance_rate(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    rate = float(value)
    if rate < 0 or rate > 1:
        return None
    return rate


def host_context_comparison(events: Sequence[Mapping[str, Any]]) -> Mapping[str, float] | None:
    """Use only the latest host comparison. A role event cannot supply this gate."""

    for event in reversed(tuple(events)):
        if not isinstance(event, Mapping):
            continue
        if event.get("kind") != "context_strategy_compared" or event.get("role") != "host":
            continue
        payload = event.get("payload")
        if not isinstance(payload, Mapping) or payload.get("strategy") != "shorter_context":
            return None
        baseline = _acceptance_rate(payload.get("baseline_acceptance"))
        shorter = _acceptance_rate(payload.get("shorter_acceptance"))
        if baseline is None or shorter is None:
            return None
        return {"baseline_acceptance": baseline, "shorter_acceptance": shorter}
    return None


def context_fold_window(
    *,
    limits: RunLimits,
    created_at: float,
    current_tokens: int,
    context_window_tokens: int,
    comparison: Mapping[str, Any] | None = None,
) -> int:
    """Keep the recent window wide when the run is healthy, narrow it under pressure.

    Pressure comes from remaining wall-clock budget and from the current request
    already occupying most of the model window. The window never drops below the
    safe floor, so continuity for the current reasoning is preserved. A host
    comparison that shows the shorter window accepts less work blocks that
    promotion and keeps the unpressured window.
    """

    base = _default_window()
    if (
        comparison is not None
        and comparison.get("shorter_acceptance", 1) < comparison.get("baseline_acceptance", 0)
    ):
        return base
    pressure = 0
    if limits.deadline is not None:
        total = max(0.0, float(limits.deadline) - float(created_at))
        if total > 0:
            remaining_fraction = max(0.0, min(1.0, (float(limits.deadline) - time.time()) / total))
            if remaining_fraction < 0.2:
                pressure += 1
    if context_window_tokens > 0 and current_tokens / float(context_window_tokens) >= 0.7:
        pressure += 1
    if pressure == 0:
        return base
    return max(_MIN_FOLD_WINDOW, base - (2 * pressure))


def fold_window_for_run(
    events: Sequence[Mapping[str, Any]],
    *,
    limits: RunLimits,
    created_at: float,
    current_tokens: int,
    context_window_tokens: int,
) -> int:
    """Resolve the fold window from host events, never from a role payload."""

    return context_fold_window(
        limits=limits,
        created_at=created_at,
        current_tokens=current_tokens,
        context_window_tokens=context_window_tokens,
        comparison=host_context_comparison(events),
    )
