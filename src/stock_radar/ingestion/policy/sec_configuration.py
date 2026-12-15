"""Offline SEC provider configuration and credential-safe preflight."""

import os
from pathlib import Path
import re
import shlex

from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider

_KEY = "SEC_USER_AGENT"
_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?SEC_USER_AGENT\s*=(.*)$")


def _read_local_user_agent(path: Path) -> str | None:
    """Read only the SEC assignment without sourcing the dotenv file."""
    try:
        with path.open(encoding="utf-8") as stream:
            matches = [
                match[1]
                for line in stream
                if (match := _ASSIGNMENT.match(line))
            ]
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise PolicyError("cannot read local SEC configuration") from None
    if not matches:
        return None
    if len(matches) != 1:
        raise PolicyError("duplicate local SEC configuration")
    return _parse_user_agent(matches[0])


def _parse_user_agent(assignment: str) -> str | None:
    try:
        fields = shlex.split(assignment, comments=True)
    except ValueError:
        raise PolicyError("invalid local SEC configuration") from None
    if len(fields) > 1:
        raise PolicyError("invalid local SEC configuration")
    return fields[0] if fields else None


def sec_provider_config() -> ProviderConfig:
    """Prefer the inherited setting and leave the environment untouched."""
    user_agent = os.environ.get(_KEY)
    if user_agent is None:
        project_root = Path(__file__).resolve().parents[4]
        user_agent = _read_local_user_agent(project_root / ".env")
    return ProviderConfig(
        Provider.SEC_EDGAR, 6, user_agent=user_agent, max_attempts=1
    )


def main() -> int:
    """Check local configuration before the operator enables live transport."""
    try:
        sec_provider_config()
    except PolicyError:
        print("BLOCKED: missing or invalid SEC User-Agent configuration")
        return 2
    print("PASS: local SEC User-Agent configuration accepted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
