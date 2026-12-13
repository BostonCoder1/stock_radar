"""Immutable acquisition resource budgets."""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class AcquisitionPolicy:
    """Finite resource bounds; attempts and rate come from Component 1."""

    max_pages: int = 1000
    timeout_seconds: float = 30.0
    initial_backoff_seconds: float = 1.0
    max_retry_delay_seconds: float = 60.0

    def __post_init__(self) -> None:
        if type(self.max_pages) is not int or self.max_pages < 1:
            raise ValueError("max_pages must be a positive integer")
        for value in (
            self.timeout_seconds,
            self.initial_backoff_seconds,
            self.max_retry_delay_seconds,
        ):
            if (
                type(value) not in (int, float)
                or not isfinite(value)
                or value <= 0
            ):
                raise ValueError(
                    "acquisition time budgets must be positive and finite"
                )
        if self.initial_backoff_seconds > self.max_retry_delay_seconds:
            raise ValueError("initial backoff exceeds retry delay budget")
