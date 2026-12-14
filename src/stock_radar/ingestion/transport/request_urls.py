"""Construct credential-free HTTPS endpoint URLs from explicit query fields."""

from urllib.parse import urlencode


def build_endpoint_url(
    host: str, path: str, query: tuple[tuple[str, str], ...] = ()
) -> str:
    """Build an endpoint URL without adding authentication fields."""
    return f"https://{host}{path}" + ("?" + urlencode(query) if query else "")
