from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.config import AppConfig, redact_secrets
from app.security.budget import check_prompt, clamp_max_tokens, enforce

from .base import (
    EmptyResponseError,
    InvalidResponseError,
    MeteringError,
    ModelRequest,
    ModelResult,
    ProviderAuthError,
    ProviderBillingError,
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
    TruncatedResponseError,
)

if TYPE_CHECKING:
    from app.storage.metering import RequestMeter


class DeepSeekProvider:
    """Small OpenAI-compatible adapter with bounded transport retries."""

    def __init__(
        self,
        config: AppConfig,
        *,
        client: Any | None = None,
        meter: RequestMeter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        max_retries: int | None = None,
    ) -> None:
        selected_retries = config.provider_max_retries if max_retries is None else max_retries
        if selected_retries < 0:
            raise ValueError("max_retries cannot be negative")
        self.config = config
        self.meter = meter
        if client is None:
            if config.deepseek_api_key is None:
                raise ProviderAuthError("DEEPSEEK_API_KEY is required for API work")
            from openai import OpenAI

            client = OpenAI(
                api_key=config.deepseek_api_key.get_secret_value(),
                base_url=config.deepseek_base_url,
                # Server-side timeouts: a hung provider must not pin a worker forever.
                timeout=config.provider_timeout_seconds,
                # This adapter owns the bounded retry loop below; SDK retries would
                # multiply the two limits.
                max_retries=0,
            )
        self.client = client
        self.sleep = sleep
        self.jitter = jitter
        self.max_retries = selected_retries

    def complete_json(self, request: ModelRequest) -> ModelResult:
        combined_prompt = f"{request.system}\n{request.user}"
        if "json" not in combined_prompt.casefold():
            raise ValueError("JSON mode requests must explicitly mention JSON")
        enforce(
            check_prompt(
                request.system, request.user, max_chars=self.config.max_prompt_chars
            )
        )
        # Callers cannot raise the output-token budget above the configured ceiling.
        max_tokens = clamp_max_tokens(request.max_tokens, cap=self.config.max_output_tokens)

        started = time.perf_counter()
        retries = 0
        limit = self.config.provider_daily_request_limit
        if self.meter is None and limit is not None:
            raise MeteringError("启用每日限额时必须配置工作区请求登记。")
        while True:
            receipt = self.meter.reserve(request.stage, retries, limit=limit) if self.meter else None
            sent = time.perf_counter()
            try:
                response = self.client.chat.completions.create(
                    model=request.model,
                    messages=[
                        {"role": "system", "content": request.system},
                        {"role": "user", "content": request.user},
                    ],
                    response_format={"type": "json_object"},
                    max_tokens=max_tokens,
                    temperature=request.temperature,
                    # DeepSeek V4 enables high-effort thinking by default. These
                    # schema-bound stages need the token budget for the JSON
                    # payload, not hidden reasoning content.
                    extra_body={"thinking": {"type": "disabled"}},
                )
            except ProviderError as error:
                self._finish(receipt, error, sent, started)
                raise
            except Exception as exc:
                error = _classify_transport_error(exc, retries=retries)
                self._finish(receipt, error, sent, started)
                if not error.retryable or retries >= self.max_retries:
                    raise error from exc
                delay = (2**retries) * (1 + 0.25 * self.jitter())
                self.sleep(delay)
                retries += 1
                continue

            # A response may be charged even if validation fails. Never retry a
            # local accounting failure as if it were a transport failure.
            try:
                result = self._normalize(response, retries)
            except ProviderError as error:
                self._finish(receipt, error, sent, started, response)
                raise
            except (ValueError, TypeError, KeyError, IndexError, RecursionError):
                error = InvalidResponseError("Provider returned a malformed response", retries=retries)
                self._finish(receipt, error, sent, started, response)
                raise error from None
            self._finish(receipt, result, sent, started, response)
            return result

    def _finish(
        self, receipt: str | None, result: ModelResult | ProviderError,
        sent: float, started: float, response: Any = None,
    ) -> None:
        now = time.perf_counter()
        usage = getattr(response, "usage", None)
        prompt = _count(getattr(usage, "prompt_tokens", None))
        completion = _count(getattr(usage, "completion_tokens", None))
        result.usage_known = prompt is not None and completion is not None
        result.input_tokens = prompt or 0
        result.output_tokens = completion or 0
        result.elapsed_ms = max(0, int((now - started) * 1000))
        result.metered = receipt is not None
        if receipt is not None and self.meter is not None:
            self.meter.finish(
                receipt, result.code if isinstance(result, ProviderError) else "ok",
                input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                usage_known=result.usage_known, elapsed_ms=max(0, int((now - sent) * 1000)),
            )

    @staticmethod
    def _normalize(response: Any, retries: int) -> ModelResult:
        choices = getattr(response, "choices", None)
        if not choices:
            raise EmptyResponseError("Provider returned no choices", retries=retries)
        choice = choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        if finish_reason == "length":
            raise TruncatedResponseError(
                "Provider response was truncated at the output-token limit",
                retries=retries,
            )
        message = getattr(choice, "message", None)
        content = getattr(message, "content", None)
        if not isinstance(content, str) or not content.strip():
            raise EmptyResponseError("Provider returned empty JSON content", retries=retries)
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise InvalidResponseError(
                f"Provider returned invalid JSON at character {exc.pos}", retries=retries
            ) from None
        if not isinstance(payload, dict):
            raise InvalidResponseError("Provider JSON response must be an object", retries=retries)

        return ModelResult(
            payload=payload,
            raw_text=content,
            retries=retries,
            model=getattr(response, "model", None),
            response_id=getattr(response, "id", None),
            finish_reason=finish_reason,
        )


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2_147_483_647 else None


def _classify_transport_error(exc: Exception, *, retries: int) -> ProviderError:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__.casefold()
    safe_message = redact_secrets(exc)
    if status in {401, 403} or "authentication" in name or "permission" in name:
        return ProviderAuthError(f"Provider authentication failed: {safe_message}", retries=retries)
    if status == 402:
        return ProviderBillingError(f"Provider billing failed: {safe_message}", retries=retries)
    if status == 429 or "ratelimit" in name or "rate_limit" in name:
        return ProviderRateLimitError(f"Provider rate limit: {safe_message}", retries=retries)
    if (
        isinstance(exc, TimeoutError)
        or "timeout" in name
        or "connection" in name
        or (isinstance(status, int) and status >= 500)
    ):
        return ProviderServerError(f"Provider temporarily unavailable: {safe_message}", retries=retries)
    return ProviderError(f"Provider request failed: {safe_message}", retries=retries)
