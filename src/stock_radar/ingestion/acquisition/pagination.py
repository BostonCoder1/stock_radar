"""Per-run page traversal and response-sequence evidence."""

from collections import deque
from dataclasses import dataclass, field
from stock_radar.ingestion.contracts.errors import (
    AcquisitionError,
    FailureCode,
)
from stock_radar.ingestion.contracts.acquisition_results import (
    PageInspection,
    PageReceipt,
)
from stock_radar.ingestion.contracts.http_requests import PageRequest
from stock_radar.ingestion.contracts.ingestion_requests import ValidatedInput
from stock_radar.ingestion.contracts.provider_adapters import Adapter
from stock_radar.ingestion.acquisition.retries import RetryingClient


@dataclass
class _PageTraversal:
    """Mutable per-run traversal state never escapes the coordinator."""

    pending: deque[PageRequest]
    visited_pages: set[PageRequest] = field(default_factory=set)
    pages: list[PageReceipt] = field(default_factory=list)
    latest_inspections: dict[tuple[str, str], PageInspection] = field(
        default_factory=dict
    )

    def fetch_next_page(
        self,
        adapter: Adapter,
        validated_input: ValidatedInput,
        client: RetryingClient,
        max_pages: int,
    ) -> None:
        page = self.pending[0]
        if len(self.pages) >= max_pages:
            raise AcquisitionError(FailureCode.PAGE_LIMIT)
        if page in self.visited_pages:
            raise AcquisitionError(FailureCode.PAGINATION_ERROR)
        self.visited_pages.add(page)
        response = client.fetch(
            adapter.authenticate(page, validated_input.config)
        )
        previous_inspection = self.latest_inspections.get(
            (page.dataset, page.identifier)
        )
        inspection = adapter.inspect(
            page, response, validated_input, previous_inspection
        )
        self._accept_page(page, inspection, len(client.attempts) - 1)

    def _accept_page(
        self,
        page: PageRequest,
        inspection: PageInspection,
        attempt_index: int,
    ) -> None:
        """Advance traversal only after the page passes envelope validation."""
        self.pages.append(PageReceipt(attempt_index, inspection))
        if inspection.observed_end is not None:
            self.latest_inspections[(page.dataset, page.identifier)] = (
                inspection
            )
        self.pending.popleft()
        self.pending.extendleft(reversed(inspection.continuations))
