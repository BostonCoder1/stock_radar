"""Offline checks for the optional OpenAI Responses adapter."""

import json
from copy import deepcopy
import pytest

openai = pytest.importorskip("openai")

from stock_radar.agents.harness.model import (  # noqa: E402
    InferenceError,
    ModelConfig,
    ModelRequest,
    OllamaModel,
    OpenAIModel,
    strict_json,
)
from stock_radar.agents.harness.state import StopReason  # noqa: E402


_SCHEMA = '{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"],"additionalProperties":false}'
_CONFIG = ModelConfig("gpt-6-luna", "test-prompt-v1", 7, 5000, 64)
_REQUEST = ModelRequest(_CONFIG, "Return the structured result.", _SCHEMA)
_RESPONSE = {
    "id": "resp_test",
    "object": "response",
    "created_at": 1,
    "status": "completed",
    "model": "gpt-6-luna",
    "parallel_tool_calls": False,
    "output": [
        {
            "id": "msg_test",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "",
                    "annotations": [],
                }
            ],
        }
    ],
    "tool_choice": "auto",
    "tools": [],
    "usage": {
        "input_tokens": 8,
        "output_tokens": 5,
        "total_tokens": 13,
        "input_tokens_details": {
            "cached_tokens": 0,
            "cache_write_tokens": 0,
        },
        "output_tokens_details": {"reasoning_tokens": 0},
    },
}


class FakeResponses:
    def __init__(
        self, result: object = None, error: Exception | None = None
    ) -> None:
        self.result = result
        self.error = error
        self.arguments: dict[str, object] = {}

    def create(self, **arguments: object) -> object:
        self.arguments = arguments
        if self.error is not None:
            raise self.error
        return self.result


class FakeClient:
    def __init__(self, responses: FakeResponses) -> None:
        self.responses = responses


def _response(
    text: str,
    *,
    status: str = "completed",
    reason: str | None = None,
    input_tokens: int = 8,
    refusal: bool = False,
) -> openai.types.responses.Response:
    data = deepcopy(_RESPONSE)
    data["status"] = status
    data["incomplete_details"] = {"reason": reason} if reason else None
    data["usage"]["input_tokens"] = input_tokens
    data["usage"]["total_tokens"] = input_tokens + 5
    if not text and not refusal:
        data["output"] = []
    if refusal:
        data["output"][0]["content"] = [
            {"type": "refusal", "refusal": "declined"}
        ]
    elif text:
        data["output"][0]["content"][0]["text"] = text
    data["output"].insert(
        0,
        {
            "id": "rs_test",
            "type": "reasoning",
            "summary": [],
            "encrypted_content": "opaque-test-reasoning-content",
        },
    )
    return openai.types.responses.Response.model_validate(data)


def _run(
    result: object = None, error: Exception | None = None
) -> tuple[str, FakeResponses]:
    client = FakeResponses(result, error)
    output = OpenAIModel(FakeClient(client)).generate(_REQUEST, 3210)
    return output, client


def test_responses_request_uses_json_schema_and_bounded_options() -> None:
    output, client = _run(_response('{"ok":true}'))
    assert output == '{"ok":true}'
    assert client.arguments["model"] == "gpt-6-luna"
    assert client.arguments["max_output_tokens"] == 64
    assert client.arguments["timeout"] == 3.21
    assert client.arguments["store"] is False
    assert "temperature" not in client.arguments
    assert "seed" not in client.arguments
    text = client.arguments["text"]
    assert isinstance(text, dict)
    output_format = text["format"]
    assert isinstance(output_format, dict)
    assert output_format["strict"] is True
    assert output_format["schema"] == json.loads(_SCHEMA)


def test_output_text_ignores_preceding_reasoning_items() -> None:
    output, _ = _run(_response('{"ok":true}'))
    assert output == '{"ok":true}'
    assert "opaque-test-reasoning-content" not in output


def test_timeout_and_incomplete_output_are_typed_failures() -> None:
    timeout_client = FakeResponses(error=TimeoutError())
    with pytest.raises(InferenceError) as timeout_error:
        OpenAIModel(FakeClient(timeout_client)).generate(_REQUEST, 2000)
    assert timeout_error.value.reason is StopReason.TIMEOUT
    incomplete_client = FakeResponses(
        _response("", status="incomplete", reason="max_output_tokens")
    )
    with pytest.raises(InferenceError) as incomplete_error:
        OpenAIModel(FakeClient(incomplete_client)).generate(_REQUEST, 2000)
    assert incomplete_error.value.reason is StopReason.BUDGET_EXHAUSTED


def test_sdk_api_failures_are_not_retried_or_returned_as_output() -> None:
    import httpx

    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    api_error = openai.APIConnectionError(request=request)
    with pytest.raises(InferenceError) as error:
        _run(error=api_error)
    assert error.value.reason is StopReason.EVIDENCE_UNAVAILABLE
    diagnostic = error.value.diagnostic
    assert diagnostic is not None
    assert diagnostic.provider == "openai"
    assert diagnostic.error_type == "APIConnectionError"
    assert diagnostic.validation == "provider_error"


def test_bad_schema_error_records_sanitized_provider_diagnostics() -> None:
    import httpx

    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx.Response(400, request=request)
    message = (
        "Invalid schema: In context=('properties', 'checks'): "
        "enum array is unsupported; bearer sk-proj-secretvalue"
    )
    provider_error = openai.BadRequestError(
        message,
        response=response,
        body={
            "code": "invalid_json_schema",
            "param": "text.format.schema",
            "message": message,
        },
    )

    with pytest.raises(InferenceError) as raised:
        _run(error=provider_error)

    diagnostic = raised.value.diagnostic
    assert diagnostic is not None
    assert diagnostic.http_status == 400
    assert diagnostic.provider_code == "invalid_json_schema"
    assert diagnostic.error_param == "text.format.schema"
    assert diagnostic.schema_path == "properties.checks"
    assert diagnostic.provider_message is not None
    assert "('properties', 'checks')" in diagnostic.provider_message
    assert "sk-proj-secretvalue" not in diagnostic.provider_message
    assert "[REDACTED]" in diagnostic.provider_message
    assert raised.value.reason is StopReason.EVIDENCE_UNAVAILABLE


def test_openai_model_retains_safe_response_usage_and_timing() -> None:
    client = FakeResponses(_response('{"ok":true}'))
    model = OpenAIModel(FakeClient(client))
    model.generate(_REQUEST, 3210)
    diagnostic = model.last_diagnostic
    assert diagnostic is not None
    assert diagnostic.validation == "accepted"
    assert diagnostic.response_status == "completed"
    assert diagnostic.input_tokens == 8
    assert diagnostic.output_tokens == 5
    assert diagnostic.elapsed_ms >= 0


def test_sdk_client_is_constructed_with_retries_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from stock_radar.agents.harness.model import _openai_client

    options: dict[str, object] = {}

    def client_factory(**kwargs: object) -> object:
        options.update(kwargs)
        return FakeClient(FakeResponses(_response('{"ok":true}')))

    monkeypatch.setattr(openai, "OpenAI", client_factory)
    _openai_client()
    assert options == {"max_retries": 0}


def test_refusal_and_invalid_usage_are_rejected() -> None:
    refusal = _response("", refusal=True)
    with pytest.raises(InferenceError) as refusal_error:
        _run(refusal)
    assert refusal_error.value.reason is StopReason.MALFORMED_RESULT
    over_budget = _response('{"ok":true}', input_tokens=1000)
    with pytest.raises(InferenceError) as budget_error:
        _run(over_budget)
    assert budget_error.value.reason is StopReason.BUDGET_EXHAUSTED


def test_invalid_json_is_rejected_by_existing_parser() -> None:
    output, _ = _run(_response("not-json"))
    with pytest.raises(InferenceError) as error:
        strict_json(output)
    assert error.value.reason is StopReason.MALFORMED_RESULT


def test_provider_specific_model_names_remain_separate() -> None:
    local_config = ModelConfig("llama3.2:1b", "prompt-v1", 1, 1000, 32)
    local_request = ModelRequest(local_config, "prompt", _SCHEMA)
    with pytest.raises(InferenceError) as error:
        OpenAIModel(FakeClient(FakeResponses(_response("{}")))).generate(
            local_request, 500
        )
    assert error.value.reason is StopReason.PERMISSION_DENIED
    openai_request = ModelRequest(_CONFIG, "prompt", _SCHEMA)
    with pytest.raises(InferenceError) as local_error:
        OllamaModel().generate(openai_request, 500)
    assert local_error.value.reason is StopReason.PERMISSION_DENIED
