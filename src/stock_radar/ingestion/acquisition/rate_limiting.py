"""Clock injection and sequential provider request pacing."""

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    """Inject time so tests never wait for provider rate limits."""

    def monotonic(self) -> float: ...

    def now(self) -> datetime: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Use monotonic pacing and UTC retrieval timestamps."""

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass
class RateLimiter:
    """Sequential request pacing shared across runs for one provider."""

    clock: Clock
    last_sent_at: float | None = None

    def wait(self, requests_per_minute: int) -> None:
        request_interval_seconds = 60 / requests_per_minute
        previous_sent_at = self.last_sent_at
        wait_seconds = (
            0.0
            if previous_sent_at is None
            else previous_sent_at
            + request_interval_seconds
            - self.clock.monotonic()
        )
        if wait_seconds > 0:
            self.clock.sleep(wait_seconds)
        self.last_sent_at = self.clock.monotonic()
