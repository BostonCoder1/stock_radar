"""Bounded Ollama and optional OpenAI model adapters."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPResponse
import json
from re import compile as compile_regex, fullmatch, sub
from time import monotonic_ns
from typing import Protocol, cast

from .contracts import ContractError, RunManifest, validate_count, validate_ids
from .state import StopReason

_MAX_BYTES = 65536
_OLLAMA_MODEL = r"[a-zA-Z0-9_.-]{1,80}:[a-zA-Z0-9_.-]{1,48}"
_OPENAI_MODEL = r"(?:gpt-[a-zA-Z0-9_.-]{1,80}|o[0-9][a-zA-Z0-9_.-]{0,80})"
_SCHEMA_CONTEXT = compile_regex(r"In context=(\([^\n]*?\)):")
_SECRET_VALUE = compile_regex(r"(?i)(bearer\s+|(?:sk|rk)-[a-z0-9_-]{8,})")
_MAX_DIAGNOSTIC_TEXT = 1000


def is_ollama_model(model: str) -> bool:
    return fullmatch(_OLLAMA_MODEL, model) is not None


def is_openai_model(model: str) -> bool:
    return fullmatch(_OPENAI_MODEL, model) is not None


class InferenceError(ValueError):
    def __init__(
        self,
        reason: StopReason,
        diagnostic: "ModelCallDiagnostic | None" = None,
    ) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.diagnostic = diagnostic


@dataclass(frozen=True, slots=True)
class ModelCallDiagnostic:
    provider: str
    elapsed_ms: int
    stop_reason: StopReason | None = None
    error_type: str | None = None
    http_status: int | None = None
    request_id: str | None = None
    response_status: str | None = None
    provider_stop_reason: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    validation: str = "not_run"
    provider_code: str | None = None
    provider_message: str | None = None
    error_param: str | None = None
    schema_path: str | None = None


@dataclass(frozen=True, slots=True)
class ModelConfig:
    model: str
    prompt_id: str
    seed: int
    timeout_ms: int
    max_output_tokens: int

    def __post_init__(self) -> None:
        validate_ids(self.prompt_id)
        if not isinstance(self.model, str) or not (
            is_ollama_model(self.model) or is_openai_model(self.model)
        ):
            raise ContractError("explicit supported model identifier required")
        validate_count(self.seed, 0, 2147483647)
        validate_count(self.timeout_ms, 1, 120000)
        validate_count(self.max_output_tokens, 1, 1024)


def authorize_model(
    manifest: RunManifest, config: ModelConfig, prompt_id: str, calculator: str
) -> None:
    if (
        manifest.model_id != config.model
        or manifest.prompt_id != config.prompt_id
        or config.prompt_id != prompt_id
        or manifest.calculator_version != calculator
        or manifest.seed != config.seed
    ):
        raise InferenceError(StopReason.PERMISSION_DENIED)


class Model(Protocol):
    def generate(self, request: ModelRequest, timeout_ms: int) -> str: ...


@dataclass(frozen=True, slots=True)
class ModelRequest:
    config: ModelConfig
    prompt: str
    schema_json: str

    def __post_init__(self) -> None:
        if (
            type(self.config) is not ModelConfig
            or not 1 <= self.prompt_bytes <= 12000
        ):
            raise ContractError("bounded typed model request required")
        if not 1 <= len(self.schema_json.encode("utf-8")) <= 4096:
            raise ContractError("bounded model schema required")
        if not isinstance(strict_json(self.schema_json), dict):
            raise ContractError("model schema object required")

    @property
    def prompt_bytes(self) -> int:
        return len(self.prompt.encode("utf-8"))

    @property
    def input_limit(self) -> int:
        return self.prompt_bytes + 32

    @property
    def reservation(self) -> int:
        return self.input_limit + self.config.max_output_tokens


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InferenceError(StopReason.MALFORMED_RESULT)
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise InferenceError(StopReason.MALFORMED_RESULT)


def strict_json(body: str) -> object:
    try:
        if not isinstance(body, str) or len(body.encode("utf-8")) > _MAX_BYTES:
            raise InferenceError(StopReason.MALFORMED_RESULT)
        return json.loads(
            body,
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except (ValueError, UnicodeError, RecursionError) as error:
        raise InferenceError(StopReason.MALFORMED_RESULT) from error


def _body(request: ModelRequest) -> bytes:
    config = request.config
    return json.dumps(
        {
            "model": config.model,
            "prompt": request.prompt,
            "raw": True,
            "stream": False,
            "format": strict_json(request.schema_json),
            "options": {
                "temperature": 0,
                "seed": config.seed,
                "num_predict": config.max_output_tokens,
                "num_ctx": max(2048, request.reservation),
            },
        },
        ensure_ascii=True,
    ).encode("ascii")


class OllamaModel:
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        if not is_ollama_model(request.config.model):
            raise InferenceError(StopReason.PERMISSION_DENIED)
        validate_count(timeout_ms, 1, request.config.timeout_ms)
        connection = HTTPConnection(
            "127.0.0.1", 11434, timeout=timeout_ms / 1000
        )
        try:
            return _exchange(connection, request)
        except TimeoutError as error:
            raise InferenceError(StopReason.TIMEOUT) from error
        except (OSError, HTTPException) as error:
            raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE) from error
        finally:
            connection.close()


def _exchange(connection: HTTPConnection, request: ModelRequest) -> str:
    connection.request(
        "POST",
        "/api/generate",
        _body(request),
        {"Content-Type": "application/json"},
    )
    with connection.getresponse() as response:
        return _read(response, request)


def _read(response: HTTPResponse, request: ModelRequest) -> str:
    if response.status != 200:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
    try:
        data = strict_json(response.read(_MAX_BYTES + 1).decode("utf-8"))
    except UnicodeError as error:
        raise InferenceError(StopReason.MALFORMED_RESULT) from error
    return _checked_output(data, request)


def _checked_output(data: object, request: ModelRequest) -> str:
    if not isinstance(data, dict) or (
        data.get("model") != request.config.model
        or data.get("done") is not True
        or data.get("done_reason") != "stop"
    ):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    counts = (data.get("prompt_eval_count"), data.get("eval_count"))
    for count, limit in zip(
        counts,
        (request.input_limit, request.config.max_output_tokens),
        strict=True,
    ):
        if type(count) is not int or not 0 < count <= limit:
            raise InferenceError(StopReason.MALFORMED_RESULT)
    output = data.get("response")
    if not isinstance(output, str):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    return output


class _OpenAIResponses(Protocol):
    def create(
        self,
        *,
        model: str,
        input: str,
        max_output_tokens: int,
        text: dict[str, object],
        store: bool,
        timeout: float,
    ) -> object: ...


class _OpenAIClient(Protocol):
    responses: _OpenAIResponses


def _openai_client() -> _OpenAIClient:
    try:
        from openai import OpenAI
    except ImportError as error:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE) from error
    return cast(_OpenAIClient, OpenAI(max_retries=0))


class OpenAIModel:
    """Bounded OpenAI Responses adapter; the SDK remains optional."""

    def __init__(self, client: _OpenAIClient | None = None) -> None:
        self._client = client
        self.last_diagnostic: ModelCallDiagnostic | None = None

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        _validate_openai_request(request, timeout_ms)
        started_ns = monotonic_ns()
        try:
            client = self._client or _openai_client()
            response = client.responses.create(
                model=request.config.model,
                input=request.prompt,
                max_output_tokens=request.config.max_output_tokens,
                text=_structured_format(request.schema_json),
                store=False,
                timeout=timeout_ms / 1000,
            )
        except Exception as error:
            diagnostic = _provider_error_diagnostic(error, started_ns)
            self.last_diagnostic = diagnostic
            _raise_openai_error(error, diagnostic)
        self.last_diagnostic = _response_diagnostic(response, started_ns)
        try:
            output = _openai_output(response, request)
        except InferenceError as error:
            self.last_diagnostic = _validation_diagnostic(
                self.last_diagnostic, error.reason
            )
            raise
        self.last_diagnostic = _validated_diagnostic(self.last_diagnostic)
        return output


def _validate_openai_request(request: ModelRequest, timeout_ms: int) -> None:
    if not is_openai_model(request.config.model):
        raise InferenceError(StopReason.PERMISSION_DENIED)
    validate_count(timeout_ms, 1, request.config.timeout_ms)


def _structured_format(schema_json: str) -> dict[str, object]:
    return {
        "format": {
            "type": "json_schema",
            "name": "stock_radar_output",
            "strict": True,
            "schema": strict_json(schema_json),
        }
    }


def _raise_openai_error(
    error: Exception, diagnostic: ModelCallDiagnostic
) -> None:
    try:
        from openai import APITimeoutError, OpenAIError
    except ImportError:
        raise InferenceError(
            StopReason.EVIDENCE_UNAVAILABLE, diagnostic
        ) from error
    if isinstance(error, APITimeoutError) or isinstance(error, TimeoutError):
        raise InferenceError(
            StopReason.TIMEOUT,
            _diagnostic_with_stop(diagnostic, StopReason.TIMEOUT),
        ) from error
    if isinstance(error, OpenAIError):
        raise InferenceError(
            StopReason.EVIDENCE_UNAVAILABLE,
            _diagnostic_with_stop(diagnostic, StopReason.EVIDENCE_UNAVAILABLE),
        ) from error
    raise error


def _provider_error_diagnostic(
    error: Exception, started_ns: int
) -> ModelCallDiagnostic:
    message = _safe_provider_text(getattr(error, "message", None))
    return ModelCallDiagnostic(
        "openai",
        _elapsed_ms(started_ns),
        error_type=type(error).__name__,
        http_status=_optional_int(getattr(error, "status_code", None)),
        request_id=_optional_str(getattr(error, "request_id", None)),
        validation="provider_error",
        provider_code=_safe_provider_text(getattr(error, "code", None)),
        provider_message=message,
        error_param=_safe_provider_text(getattr(error, "param", None)),
        schema_path=_schema_path(message),
    )


def _safe_provider_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    sanitized = _SECRET_VALUE.sub("[REDACTED]", value)
    return sanitized[:_MAX_DIAGNOSTIC_TEXT]


def _schema_path(message: str | None) -> str | None:
    if message is None:
        return None
    match = _SCHEMA_CONTEXT.search(message)
    if match is None:
        return None
    try:
        context = ast.literal_eval(match.group(1))
    except (SyntaxError, ValueError):
        return None
    if not isinstance(context, tuple) or not all(
        isinstance(part, str) for part in context
    ):
        return None
    return ".".join(context)


def _diagnostic_with_stop(
    diagnostic: ModelCallDiagnostic, reason: StopReason
) -> ModelCallDiagnostic:
    return ModelCallDiagnostic(
        diagnostic.provider,
        diagnostic.elapsed_ms,
        stop_reason=reason,
        error_type=diagnostic.error_type,
        http_status=diagnostic.http_status,
        request_id=diagnostic.request_id,
        response_status=diagnostic.response_status,
        provider_stop_reason=diagnostic.provider_stop_reason,
        input_tokens=diagnostic.input_tokens,
        output_tokens=diagnostic.output_tokens,
        validation=diagnostic.validation,
        provider_code=diagnostic.provider_code,
        provider_message=diagnostic.provider_message,
        error_param=diagnostic.error_param,
        schema_path=diagnostic.schema_path,
    )


def _response_diagnostic(
    response: object, started_ns: int
) -> ModelCallDiagnostic:
    from openai.types.responses import Response

    if not isinstance(response, Response):
        return ModelCallDiagnostic(
            "openai",
            _elapsed_ms(started_ns),
            validation="invalid_response_type",
        )
    usage = response.usage
    details = response.incomplete_details
    return ModelCallDiagnostic(
        "openai",
        _elapsed_ms(started_ns),
        request_id=response.id,
        response_status=response.status,
        provider_stop_reason=details.reason if details else None,
        input_tokens=usage.input_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        validation="received",
    )


def _validation_diagnostic(
    diagnostic: ModelCallDiagnostic | None, reason: StopReason
) -> ModelCallDiagnostic:
    if diagnostic is None:
        return ModelCallDiagnostic("openai", 0, reason, validation="failed")
    return ModelCallDiagnostic(
        diagnostic.provider,
        diagnostic.elapsed_ms,
        reason,
        diagnostic.error_type,
        diagnostic.http_status,
        diagnostic.request_id,
        diagnostic.response_status,
        diagnostic.provider_stop_reason,
        diagnostic.input_tokens,
        diagnostic.output_tokens,
        "failed",
        diagnostic.provider_code,
        diagnostic.provider_message,
        diagnostic.error_param,
        diagnostic.schema_path,
    )


def _validated_diagnostic(
    diagnostic: ModelCallDiagnostic | None,
) -> ModelCallDiagnostic | None:
    if diagnostic is None:
        return None
    return ModelCallDiagnostic(
        diagnostic.provider,
        diagnostic.elapsed_ms,
        request_id=diagnostic.request_id,
        response_status=diagnostic.response_status,
        provider_stop_reason=diagnostic.provider_stop_reason,
        input_tokens=diagnostic.input_tokens,
        output_tokens=diagnostic.output_tokens,
        validation="accepted",
        provider_code=diagnostic.provider_code,
        provider_message=diagnostic.provider_message,
        error_param=diagnostic.error_param,
        schema_path=diagnostic.schema_path,
    )


def _elapsed_ms(started_ns: int) -> int:
    return max(0, (monotonic_ns() - started_ns) // 1_000_000)


def _optional_int(value: object) -> int | None:
    return value if type(value) is int else None


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _openai_output(response: object, request: ModelRequest) -> str:
    from openai.types.responses import Response

    if not isinstance(response, Response):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    if response.status != "completed":
        _raise_incomplete(response)
    if _has_refusal(response):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    _validate_openai_usage(response, request)
    output = response.output_text
    if not output or len(output.encode("utf-8")) > _MAX_BYTES:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    return output


def _raise_incomplete(response: object) -> None:
    from openai.types.responses import Response

    if not isinstance(response, Response):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    details = response.incomplete_details
    reason = details.reason if details is not None else ""
    stop_reason = (
        StopReason.BUDGET_EXHAUSTED
        if reason == "max_output_tokens"
        else StopReason.MALFORMED_RESULT
    )
    raise InferenceError(stop_reason)


def _has_refusal(response: object) -> bool:
    from openai.types.responses import Response

    if not isinstance(response, Response):
        return True
    return any(
        item.type == "message"
        and any(content.type == "refusal" for content in item.content)
        for item in response.output
    )


def _validate_openai_usage(response: object, request: ModelRequest) -> None:
    from openai.types.responses import Response

    if not isinstance(response, Response) or response.usage is None:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    usage = response.usage
    if (
        usage.input_tokens + usage.output_tokens > request.reservation
        or usage.output_tokens > request.config.max_output_tokens
    ):
        raise InferenceError(StopReason.BUDGET_EXHAUSTED)
