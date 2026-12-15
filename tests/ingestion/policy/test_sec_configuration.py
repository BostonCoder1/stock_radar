"""Exercise local SEC configuration without reading private test inputs."""

from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from stock_radar.ingestion.policy import sec_configuration as launcher
from stock_radar.ingestion.adapters.sec_edgar_adapter import SecEdgarAdapter
from stock_radar.ingestion.contracts.ingestion_requests import IngestionRequest
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.policy.input_policy import validate_input
from stock_radar.ingestion.transport import http_transport

SYNTHETIC_AGENT = "SyntheticResearch contact@example.invalid"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    module = (
        root
        / "src"
        / "stock_radar"
        / "ingestion"
        / "policy"
        / "sec_configuration.py"
    )
    module.parent.mkdir(parents=True)
    monkeypatch.setattr(launcher, "__file__", str(module))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    return root


def test_local_setting_reaches_mocked_wire_header(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (project / ".env").write_text(f'SEC_USER_AGENT="{SYNTHETIC_AGENT}"\n')
    config = launcher.sec_provider_config()
    for scope in (Scope.FILINGS, Scope.FINANCIAL_FACTS):
        _verify_header(scope, config, monkeypatch)
    assert launcher.main() == 0
    assert SYNTHETIC_AGENT not in capsys.readouterr().out


def _verify_header(
    scope: Scope, config: ProviderConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _sec_request(scope)
    validated = validate_input(request, {Provider.SEC_EDGAR: config})
    adapter = SecEdgarAdapter()
    (page,) = adapter.plan(validated)
    opener = Mock()
    opener.open.side_effect = http_transport.URLError("synthetic")
    monkeypatch.setattr(http_transport, "build_opener", lambda *_: opener)
    with pytest.raises(http_transport.TransportError):
        http_transport.UrllibTransport(allow_live=True).send(
            adapter.authenticate(page, config),
            20,
        )
    assert (
        opener.open.call_args.args[0].get_header("User-agent")
        == SYNTHETIC_AGENT
    )


def _sec_request(scope: Scope) -> IngestionRequest:
    day = date(2026, 1, 16)
    return IngestionRequest(
        "offline",
        scope.value,
        Provider.SEC_EDGAR,
        scope,
        day,
        day,
        datetime(2026, 1, 16, 21, tzinfo=timezone.utc),
        ciks=("0000320193",),
    )


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "OTHER=1\n",
        'SEC_USER_AGENT=""\n',
        'SEC_USER_AGENT="private-marker\n',
    ],
)
def test_failed_preflight_creates_no_transport(
    project: Path,
    contents: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if contents is not None:
        (project / ".env").write_text(contents)
    monkeypatch.setattr(
        http_transport,
        "build_opener",
        lambda *_: pytest.fail("transport created"),
    )
    assert launcher.main() == 2
    assert (
        capsys.readouterr().out
        == "BLOCKED: missing or invalid SEC User-Agent configuration\n"
    )


def test_environment_setting_takes_precedence(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (project / ".env").write_text('SEC_USER_AGENT="Ignored Local"\n')
    monkeypatch.setenv("SEC_USER_AGENT", SYNTHETIC_AGENT)
    assert launcher.sec_provider_config().user_agent == SYNTHETIC_AGENT
    monkeypatch.setenv("SEC_USER_AGENT", "")
    assert launcher.main() == 2
