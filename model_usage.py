"""OpenRouter response metadata scoped to one user action."""

from contextlib import contextmanager
from contextvars import ContextVar
import math

_calls: ContextVar[list | None] = ContextVar("model_calls", default=None)


@contextmanager
def capture():
    calls = []
    token = _calls.set(calls)
    try:
        yield calls
    finally:
        _calls.reset(token)


def record(model: str, response: dict) -> None:
    calls = _calls.get()
    if calls is None:
        return
    usage = response.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if not isinstance(cost, (int, float)) or not math.isfinite(cost):
        cost = None
    actual = response.get("model")
    calls.append((actual if isinstance(actual, str) and actual else model, cost))


def totals() -> tuple[str | None, float | None]:
    calls = _calls.get() or []
    models = dict.fromkeys(model for model, _ in calls)
    costs = [cost for _, cost in calls if cost is not None]
    return ", ".join(models) or None, sum(costs) if costs else None
