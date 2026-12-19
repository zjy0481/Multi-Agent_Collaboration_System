"""Provider feedback shared by the scheduler and the durable retry planner."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import time


def retry_after(value):
    """Parse HTTP delay seconds or an HTTP date. Ignore malformed provider hints."""
    if not value:
        return None
    try:
        seconds = float(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp() - time.time()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(seconds, 3600.0)


def decision_budget(deadline, profile):
    if not deadline:
        return None
    remaining = (datetime.fromisoformat(deadline) - datetime.now(timezone.utc)).total_seconds()
    # Reserve part of the remaining goal time for review and final confirmation.
    reserve = min(45, remaining * 0.2) if profile == "work" else min(5, remaining * 0.05)
    return max(0.0, remaining - reserve)


class ProviderPressure:
    """Reduce new launches without interrupting work already in flight."""

    def __init__(self):
        self.resume_at = 0.0
        self.reduced_until = 0.0
        self.last_failure = float("-inf")
        self.divisor = 1

    def observe(self, attempt):
        now = time.monotonic()
        code = attempt.get("http_status")
        if code == 429 or (code == 503 and attempt.get("retry_after_seconds")):
            self.resume_at = max(self.resume_at, now + (attempt.get("retry_after_seconds") or 2))
        elif (code in (408, 500, 502, 503, 504) or attempt["outcome"] in ("timeout", "decision_timeout")
              or attempt.get("stream_failure") in ("disconnected", "unexpected_eof")):
            previous, self.last_failure = self.last_failure, now
            if now - previous > 30:
                return
        else:
            return
        self.divisor = min(4, self.divisor * 2) if now < self.reduced_until else 2
        self.reduced_until = max(now, self.resume_at) + 60

    def capacity(self, maximum, *, now=None):
        now = time.monotonic() if now is None else now
        if now < self.resume_at:
            return 0
        return max(1, maximum // self.divisor) if now < self.reduced_until else maximum

    def wait_seconds(self):
        return max(0.0, self.resume_at - time.monotonic())
