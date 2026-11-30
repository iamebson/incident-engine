"""Retry backoff, shared by probe retries and alert delivery retries.

Lives in its own module so `services` can use it without importing the worker —
which would create a services → worker → services import cycle.
"""

from __future__ import annotations

import random


def backoff_delay(
    attempts: int,
    *,
    base_seconds: float,
    cap_seconds: float,
    rng: random.Random | None = None,
) -> float:
    """Exponential backoff with "equal jitter".

    `attempts` is 1-based (the first retry is 1). The jittered value is always
    between half and all of the nominal delay, which:
      * guarantees forward progress (never a near-zero sleep), and
      * spreads a herd of items that failed together across a window, instead of
        retrying in lockstep and re-creating the spike that caused the failure.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    if base_seconds <= 0:
        raise ValueError("base_seconds must be > 0")
    if cap_seconds < base_seconds:
        raise ValueError("cap_seconds must be >= base_seconds")

    # Bound the exponent before it is used: the delay is capped anyway, and this
    # keeps a pathological attempt count from computing 2**10000. The float base
    # is deliberate — `int ** int` is typed `Any` (it may return a float for a
    # negative exponent), which would silently propagate `Any` through the whole
    # calculation.
    exponent = min(attempts - 1, 32)
    nominal = min(base_seconds * (2.0**exponent), cap_seconds)
    half = nominal / 2.0
    # Split rather than `rng or random`: the module and a Random instance have
    # the same method but not the same type, and the union defeats type checking.
    if rng is not None:
        return half + rng.uniform(0.0, half)
    return half + random.uniform(0.0, half)
