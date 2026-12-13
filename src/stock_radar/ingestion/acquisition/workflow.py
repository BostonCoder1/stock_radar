"""Coordinate provider acquisition without persistence or normalization."""

from collections import deque
from collections.abc import Mapping
from pathlib import Path
from stock_radar.ingestion.contracts.errors import (
    AcquisitionError,
    FailureCode,
    PolicyError,
)
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.acquisition_results import (
    AcquisitionResult,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.massive_reference import (
    DatedTickerReference,
    MAX_REFERENCE_REQUESTS,
)
from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.provider_adapters import Adapter
from stock_radar.ingestion.acquisition.pagination import _PageTraversal
from stock_radar.ingestion.acquisition.rate_limiting import (
    Clock,
    RateLimiter,
    SystemClock,
)
from stock_radar.ingestion.acquisition.retries import RetryingClient
from stock_radar.ingestion.adapters.massive_adapter import MassiveAdapter
from stock_radar.ingestion.adapters.fmp_adapter import FmpAdapter
from stock_radar.ingestion.adapters.sec_edgar_adapter import SecEdgarAdapter
from stock_radar.ingestion.sec_evidence_plan import (
    SecHistoryAuthorization,
    verify_sec_history_request,
)
from stock_radar.ingestion.transport.http_transport import Transport


class Acquirer:
    """Sequential acquirer; reuse it to retain pacing across ingestion runs."""

    def __init__(
        self,
        transport: Transport,
        policy: AcquisitionPolicy | None = None,
        clock: Clock | None = None,
        symbol_ciks: Mapping[str, str] | None = None,
    ) -> None:
        self._transport = transport
        self._policy = policy if policy is not None else AcquisitionPolicy()
        self._clock = clock if clock is not None else SystemClock()
        self._adapters: dict[Provider, Adapter] = {
            Provider.MASSIVE: MassiveAdapter(),
            Provider.FMP: FmpAdapter(),
            Provider.SEC_EDGAR: SecEdgarAdapter(symbol_ciks),
        }
        self._limiters: dict[Provider, RateLimiter] = {}
        self._reference_requests: dict[str, set[str]] = {}

    def acquire(self, validated_input: ValidatedInput) -> AcquisitionResult:
        """Return complete or failed evidence; preflight configuration fails fast."""
        if not isinstance(validated_input, ValidatedInput):
            raise PolicyError(
                "acquisition requires a Component 1 ValidatedInput"
            )
        adapter = self._adapters[validated_input.request.provider]
        pages = adapter.plan(validated_input)
        target = validated_input.request.ticker_reference
        if target is not None:
            self._reserve_reference(target)
        return self._acquire_pages(validated_input, pages)

    def _reserve_reference(self, target: DatedTickerReference) -> None:
        requested = self._reference_requests.setdefault(
            target.authorization_id, set()
        )
        if (
            target.request_id in requested
            or len(requested) >= MAX_REFERENCE_REQUESTS
        ):
            raise PolicyError(
                "dated reference authorization budget exhausted or repeated"
            )
        requested.add(target.request_id)

    def acquire_sec_history(
        self,
        validated_input: ValidatedInput,
        approval: SecHistoryAuthorization,
        archives: tuple[Path, ...],
    ) -> AcquisitionResult:
        """Fetch one approved history page after read-only evidence preflight."""
        page = verify_sec_history_request(validated_input, approval, archives)
        return self._acquire_pages(validated_input, (page,))

    def _acquire_pages(
        self, validated_input: ValidatedInput, pages: tuple[PageRequest, ...]
    ) -> AcquisitionResult:
        adapter = self._adapters[validated_input.request.provider]
        traversal = _PageTraversal(deque(pages))
        client = self._create_retrying_client(validated_input, adapter)
        failure = self._traverse_pages(
            traversal, adapter, validated_input, client
        )
        return AcquisitionResult(
            validated_input.request,
            tuple(client.attempts),
            tuple(traversal.pages),
            tuple(traversal.pending),
            failure,
        )

    def _create_retrying_client(
        self, validated_input: ValidatedInput, adapter: Adapter
    ) -> RetryingClient:
        provider_config = validated_input.config
        limiter = self._limiters.setdefault(
            provider_config.provider, RateLimiter(self._clock)
        )
        effective_rate = provider_config.requests_per_minute
        if adapter.max_requests_per_minute is not None:
            effective_rate = min(
                effective_rate, adapter.max_requests_per_minute
            )
        return RetryingClient(
            self._transport,
            self._clock,
            limiter,
            self._policy,
            effective_rate,
            provider_config.max_attempts,
        )

    def _traverse_pages(
        self,
        traversal: _PageTraversal,
        adapter: Adapter,
        validated_input: ValidatedInput,
        client: RetryingClient,
    ) -> FailureCode | None:
        try:
            while traversal.pending:
                traversal.fetch_next_page(
                    adapter, validated_input, client, self._policy.max_pages
                )
        except AcquisitionError as failure:
            return failure.code
        return None
