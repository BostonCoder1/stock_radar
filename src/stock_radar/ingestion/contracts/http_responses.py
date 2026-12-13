"""Immutable original HTTP response bytes and metadata."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class HttpResponse:
    """Original entity bytes, without JSON reserialization or decompression."""

    status: int
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)
    body_complete: bool = True

    def __post_init__(self) -> None:
        if type(self.status) is not int or not 100 <= self.status <= 599:
            raise ValueError("HTTP status must be an integer from 100 to 599")
        if (
            not isinstance(self.body, bytes)
            or type(self.body_complete) is not bool
        ):
            raise ValueError(
                "HTTP response requires bytes and a completion flag"
            )
        if not isinstance(self.headers, tuple) or any(
            not isinstance(pair, tuple)
            or len(pair) != 2
            or any(not isinstance(value, str) for value in pair)
            for pair in self.headers
        ):
            raise ValueError("HTTP headers require immutable string pairs")

    def header(self, name: str) -> str | None:
        """Look up response metadata without depending on header casing."""
        return next(
            (
                value
                for key, value in self.headers
                if key.lower() == name.lower()
            ),
            None,
        )
