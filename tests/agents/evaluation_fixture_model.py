"""Stable scripted model used by the E3/E4 comparison fixtures."""

import json

from stock_radar.agents.harness.model import ModelRequest


class EvaluationSpecialistModel:
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        payload = json.loads(request.prompt.split("\n", 1)[1])
        options = payload["claim_options"]
        assert isinstance(options, list)
        selected = min(options, key=_claim_content_order)
        return json.dumps({"claims": [selected]})


def _claim_content_order(claim: object) -> tuple[bool, str, str, str]:
    assert isinstance(claim, dict)
    value = claim.get("value")
    return (
        value is None,
        str(claim.get("kind", "")),
        str(value or ""),
        str(claim.get("unit") or ""),
    )
