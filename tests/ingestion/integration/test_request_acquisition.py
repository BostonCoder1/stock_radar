"""Component 1 request-policy handoff to Component 2 acquisition."""

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    submissions_payload,
    validated_request,
)

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.errors import PolicyError
from stock_radar.ingestion.contracts.provider_types import Provider, Scope


@pytest.mark.parametrize(
    "provider,scope,payload,count",
    [
        (
            Provider.MASSIVE,
            Scope.MARKET_PRICES,
            {"status": "OK", "results": []},
            1,
        ),
        (
            Provider.MASSIVE,
            Scope.CORPORATE_ACTIONS,
            {"status": "OK", "results": []},
            2,
        ),
        (Provider.FMP, Scope.FUNDAMENTALS, [], 10),
        (Provider.SEC_EDGAR, Scope.FILINGS, submissions_payload(), 1),
        (
            Provider.SEC_EDGAR,
            Scope.FINANCIAL_FACTS,
            {"cik": 320193, "facts": {}},
            1,
        ),
    ],
)
def test_authorized_provider_scope_handoffs(
    provider: Provider,
    scope: Scope,
    payload: object,
    count: int,
) -> None:
    transport = ScriptedTransport([json_response(payload)] * count)
    validated_input = validated_request(provider, scope)
    acquisition_result = Acquirer(transport, clock=FakeClock()).acquire(
        validated_input
    )
    assert acquisition_result.traversal_complete
    assert acquisition_result.complete == (provider == Provider.MASSIVE)
    assert acquisition_result.request is validated_input.request
    assert (
        acquisition_result.page_count
        == acquisition_result.attempt_count
        == count
    )
    assert acquisition_result.pending == ()
    assert all(
        attempt.retrieved_at.utcoffset().total_seconds() == 0
        for attempt in acquisition_result.attempts
    )


def test_acquirer_requires_validated_component_one_handoff() -> None:
    transport = ScriptedTransport([])
    with pytest.raises(PolicyError, match="Component 1"):
        Acquirer(transport, clock=FakeClock()).acquire({})
    assert transport.requests == []
