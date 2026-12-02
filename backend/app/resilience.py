"""Gemini can be briefly overloaded (503), slow (504/timeouts) or rate-limited (429), especially
on the free tier. These helpers retry with backoff and fall back to lighter models, so a senior's
task degrades to "a bit slower" instead of "something went wrong"."""

import asyncio
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")
log = logging.getLogger("nextstep")

TRANSIENT_CODES = {408, 429, 500, 502, 503, 504}


class AIUnavailable(Exception):
    """Gemini can't serve this request right now. kind: "busy" (try again soon) or "quota"."""

    def __init__(self, kind: str, retry_after_s: int = 60):
        super().__init__(kind)
        self.kind = kind
        self.retry_after_s = retry_after_s


def quota_exhausted(e: BaseException) -> bool:
    """Daily/plan quota (429 with a long retry, or a PerDay quota id): retrying now is pointless."""
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if code == 402:  # prepaid credits depleted
        return True
    if code != 429:
        return False
    text = str(e)
    if "PerDay" in text or "billing details" in text or "prepayment" in text:
        return True
    m = re.search(r"retryDelay'?\"?:\s*'?\"?(\d+)s", text)
    return bool(m and int(m.group(1)) > 120)
_TRANSIENT_NAMES = ("Timeout", "Connection", "RateLimit", "InternalServer", "ServiceUnavailable", "Overloaded")


def is_transient(e: BaseException) -> bool:
    if quota_exhausted(e):
        return False
    for attr in ("code", "status_code"):
        if getattr(e, attr, None) in TRANSIENT_CODES:
            return True
    if isinstance(e, (TimeoutError, asyncio.TimeoutError)):
        return True
    return any(n in type(e).__name__ for n in _TRANSIENT_NAMES)


async def retry(fn: Callable[[], Awaitable[T]], attempts: int = 2, base_delay: float = 1.0, what: str = "") -> T:
    """Retries transient failures with jittered exponential backoff; other errors propagate."""
    for i in range(attempts):
        try:
            return await fn()
        except Exception as e:
            if not is_transient(e) or i == attempts - 1:
                raise
            delay = base_delay * 2**i + random.uniform(0, 0.5)
            log.warning("%s transient failure (%s); retrying in %.1fs", what, type(e).__name__, delay)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


# A model that just failed with overload (503), a gateway timeout (504) or our own timeout is
# skipped for a while, so the next steps go straight to a model that is answering instead of
# waiting ~20 s on one that is not. Gemini overload usually lasts minutes, not seconds.
COOLDOWN_S = 90.0
QUOTA_COOLDOWN_S = 3600.0  # a daily quota will not come back within minutes
_cool_until: dict[str, float] = {}


def reset_cooldowns() -> None:
    _cool_until.clear()


def _overloaded(e: BaseException) -> bool:
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    return (code in (503, 504) or isinstance(e, (TimeoutError, asyncio.TimeoutError))
            or "Timeout" in type(e).__name__ or "DEADLINE_EXCEEDED" in str(e))


def _in_order(models: list[str]) -> list[str]:
    """Models not cooling down first (in their configured order), cooled ones as a last resort."""
    now = time.monotonic()
    ready = [m for m in models if _cool_until.get(m, 0.0) <= now]
    return ready + [m for m in models if m not in ready]


async def first_working(models: list[str], call: Callable[[str], Awaitable[T]], what: str = "") -> tuple[str, T]:
    """Tries each model once, in order (the last one with one retry); returns the model that
    answered and its result. Retrying a slow or overloaded model only burns the user's time when
    a backup model is available."""
    quota_hit = False
    order = _in_order(list(dict.fromkeys(models)))
    for i, model in enumerate(order):
        attempts = 2 if i == len(order) - 1 else 1
        try:
            result = await retry(lambda: call(model), attempts=attempts, what=f"{what}[{model}]")
            _cool_until.pop(model, None)
            return model, result
        except Exception as e:
            if quota_exhausted(e):
                # Quotas are per model: another model may still have some left.
                quota_hit = True
                _cool_until[model] = time.monotonic() + QUOTA_COOLDOWN_S
                log.warning("%s: %s quota exhausted, trying next model", what, model)
                continue
            if not is_transient(e):
                raise
            if _overloaded(e):
                _cool_until[model] = time.monotonic() + COOLDOWN_S
            log.warning("%s: %s unavailable (%s), trying next model", what, model, type(e).__name__)
    raise AIUnavailable("quota" if quota_hit else "busy", retry_after_s=3600 if quota_hit else 60)
