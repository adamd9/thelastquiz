from __future__ import annotations

import json
import os
import time
from typing import Union

import httpx
from tenacity import AsyncRetrying, retry_if_not_exception_type, stop_after_attempt, wait_exponential

from ..core.budget import BudgetError, fetch_route, spend_guard
from .base import ChatResponse


class OpenRouterAdapter:
    id = "openrouter"

    def __init__(self, model: str, api_key_env: str) -> None:
        self.model = model
        self.api_key = os.environ.get(api_key_env, "")
        self.request_timeout_s = 30.0
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
        if proxy:
            self.client = httpx.AsyncClient(
                base_url="https://openrouter.ai/api/v1", proxy=proxy
            )
        else:
            self.client = httpx.AsyncClient(base_url="https://openrouter.ai/api/v1")

    def _prepare(self, messages, params):
        """Shape params to the route's capabilities and, when a spend cap is
        configured, attach routing limits. Returns (payload, route, guard)."""
        guard = spend_guard()
        prompt_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
        route = fetch_route(self.model, strict=guard is not None, prompt_bytes_bound=prompt_bytes)
        shaped = dict(params or {})
        dropped: list[str] = []
        if route is not None:
            if route.supported:
                for name in ("temperature", "reasoning"):
                    if name in shaped and name not in route.supported:
                        shaped.pop(name)
                        dropped.append(name)
            limit = route.max_completion_tokens
            if limit and isinstance(shaped.get("max_tokens"), int) and shaped["max_tokens"] > limit:
                shaped["max_tokens"] = limit
        payload = {"model": self.model, "messages": messages, **shaped}
        if guard is not None:
            payload["usage"] = {"include": True}
            payload["provider"] = {
                "require_parameters": True,
                "max_price": {
                    "prompt": route.prompt * 1_000_000,
                    "completion": route.completion * 1_000_000,
                },
            }
        return payload, shaped, dropped, route, guard, prompt_bytes

    async def _post_once(self, payload, headers, route, guard, prompt_bytes):
        reservation = None
        charge: float | None = None  # None = keep the reserved worst case
        if guard is not None:
            max_tokens = payload.get("max_tokens") or route.max_completion_tokens
            if not isinstance(max_tokens, int) or max_tokens <= 0:
                raise BudgetError(f"No completion bound for {self.model}; refusing to spend.")
            reservation = guard.reserve(self.model, route.estimate(prompt_bytes, max_tokens))
        try:
            resp = await self.client.post(
                "/chat/completions", json=payload, headers=headers, timeout=self.request_timeout_s
            )
            resp.raise_for_status()
            charge = self._actual_cost(resp, route)
            return resp
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500:
                charge = 0.0
            raise Exception(self._format_api_error(e.response)) from e
        except Exception as e:
            raise Exception(
                f"OpenRouter API request failed for model '{self.model}': {str(e)}"
            ) from e
        finally:
            if reservation is not None:
                guard.settle(reservation, charge)

    @staticmethod
    def _actual_cost(resp, route) -> float | None:
        try:
            usage = resp.json().get("usage") or {}
        except Exception:
            return None
        reported = usage.get("cost")
        if isinstance(reported, (int, float)) and reported >= 0:
            return float(reported)
        tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if route is not None and isinstance(tokens_in, int) and isinstance(tokens_out, int):
            return tokens_in * route.prompt + tokens_out * route.completion + route.request
        return None

    async def send(
        self, messages: list[dict[str, str]], params: Union[dict, None] = None
    ) -> ChatResponse:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload, effective, dropped, route, guard, prompt_bytes = self._prepare(messages, params)
        start = time.perf_counter()
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential(min=1, max=4),
            retry=retry_if_not_exception_type(BudgetError),
            reraise=True,
        ):
            with attempt:
                resp = await self._post_once(payload, headers, route, guard, prompt_bytes)
        latency_ms = int((time.perf_counter() - start) * 1000)
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        refusal = message.get("refusal")
        text = message.get("content")
        text_source = "content"
        # Reasoning models sometimes return the answer only in `reasoning` with an
        # empty `content` (especially when the completion was cut short); fall back
        # to it so we don't mislabel a truncated reply as "no answer".
        if not text and not refusal and choice.get("finish_reason") != "content_filter":
            text = message.get("reasoning") or ""
            text_source = "reasoning" if text else "empty"
        finish_reason = choice.get("finish_reason")
        tokens_in = data.get("usage", {}).get("prompt_tokens")
        tokens_out = data.get("usage", {}).get("completion_tokens")
        served = data.get("model")
        return ChatResponse(
            text=text or "",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
            finish_reason=finish_reason,
            native_finish_reason=choice.get("native_finish_reason"),
            refusal=refusal,
            response_id=data.get("id"),
            text_source=text_source,
            served_model=served,
            served_provider=data.get("provider"),
            # Unknown routes cannot prove a reroute; known ones must match exactly.
            rerouted=bool(route is not None and served and served not in route.served_names),
            effective_params=effective,
            dropped_params=dropped,
            cost_usd=self._actual_cost(resp, route),
        )

    def _format_api_error(self, response: httpx.Response) -> str:
        try:
            payload = response.json()
        except Exception:
            payload = {}
        error = payload.get("error", {})
        message = error.get("message") or payload.get("message") or response.text
        status = response.status_code
        if status == 401:
            return "❌ Authentication failed for OpenRouter API. Check OPENROUTER_API_KEY."
        if status == 404 and "model" in str(message).lower():
            return f"❌ OpenRouter model '{self.model}' not found or not accessible."
        return f"❌ OpenRouter API error ({status}): {message}"
