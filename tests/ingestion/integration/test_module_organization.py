"""Regression checks for canonical contracts and provider package boundaries."""

import ast
from dataclasses import fields
from importlib import import_module
from inspect import signature
from pathlib import Path

import pytest

from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.http_requests import HttpRequest
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.ingestion_requests import (
    IngestionRequest,
    ValidatedInput,
)
from stock_radar.ingestion.contracts.provider_config import ProviderConfig

PROJECT_ROOT = Path(__file__).resolve().parents[3]
INGESTION_ROOT = PROJECT_ROOT / "src" / "stock_radar" / "ingestion"


@pytest.mark.parametrize(
    "module,name,parameters",
    [
        (
            "stock_radar.ingestion.policy.input_policy",
            "validate_input",
            ("request", "configs"),
        ),
        (
            "stock_radar.ingestion.acquisition.workflow",
            "Acquirer",
            ("transport", "policy", "clock", "symbol_ciks"),
        ),
        (
            "stock_radar.ingestion.acquisition.retries",
            "retry_delay",
            ("response", "attempt_number", "policy", "now"),
        ),
        (
            "stock_radar.ingestion.transport.request_urls",
            "build_endpoint_url",
            ("host", "path", "query"),
        ),
        (
            "stock_radar.ingestion.adapters.massive_adapter",
            "sanitize_continuation_url",
            ("value", "page"),
        ),
    ],
)
def test_public_parameter_names_remain_compatible(
    module: str, name: str, parameters: tuple[str, ...]
) -> None:
    public_callable = getattr(import_module(module), name)
    assert tuple(signature(public_callable).parameters) == parameters


@pytest.mark.parametrize(
    "model,names",
    [
        (
            IngestionRequest,
            (
                "run_id",
                "request_id",
                "provider",
                "scope",
                "start_date",
                "end_date",
                "cutoff",
                "symbols",
                "ciks",
                "primary_document",
                "ticker_reference",
            ),
        ),
        (
            ProviderConfig,
            (
                "provider",
                "requests_per_minute",
                "api_key",
                "user_agent",
                "max_attempts",
            ),
        ),
        (ValidatedInput, ("request", "config")),
        (
            AcquisitionPolicy,
            (
                "max_pages",
                "timeout_seconds",
                "initial_backoff_seconds",
                "max_retry_delay_seconds",
            ),
        ),
        (HttpRequest, ("page", "headers", "secret_query")),
        (HttpResponse, ("status", "headers", "body", "body_complete")),
        (
            AcquisitionResult,
            ("request", "attempts", "pages", "pending", "error"),
        ),
    ],
)
def test_public_dataclass_field_names_remain_compatible(
    model: type, names: tuple[str, ...]
) -> None:
    assert tuple(field.name for field in fields(model)) == names
    if model is IngestionRequest:
        assert fields(model)[-1].default is None


@pytest.mark.parametrize("path", sorted(INGESTION_ROOT.rglob("*.py")))
def test_active_implementation_does_not_import_compatibility_modules(
    path: Path,
) -> None:
    imports = [
        node.module
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom)
    ]
    assert all(
        module.startswith("stock_radar.ingestion.")
        for module in imports
        if module and module.startswith("stock_radar.")
    )


@pytest.mark.parametrize("provider", ["massive", "fmp", "sec_edgar"])
def test_provider_adapters_do_not_import_other_providers(
    provider: str,
) -> None:
    path = INGESTION_ROOT / "adapters" / f"{provider}_adapter.py"
    imports = {
        node.module
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom)
    }
    other_providers = {
        f"stock_radar.ingestion.adapters.{name}_adapter"
        for name in ("massive", "fmp", "sec_edgar")
        if name != provider
    }
    assert not imports.intersection(other_providers)


def test_request_execution_does_not_depend_on_traversal_or_providers() -> None:
    path = INGESTION_ROOT / "acquisition" / "retries.py"
    imports = {
        node.module
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom)
    }
    assert "stock_radar.ingestion.acquisition.workflow" not in imports
    assert not any(
        name and name.startswith("stock_radar.ingestion.adapters")
        for name in imports
    )
