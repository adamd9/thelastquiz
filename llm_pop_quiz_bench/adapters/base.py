from __future__ import annotations

from typing import Protocol, Union, TypedDict


class ChatResponse(TypedDict, total=False):
    text: str
    tokens_in: Union[int, None]
    tokens_out: Union[int, None]
    latency_ms: int
    finish_reason: Union[str, None]
    native_finish_reason: Union[str, None]
    refusal: Union[str, None]
    response_id: Union[str, None]
    text_source: str
    served_model: Union[str, None]
    served_provider: Union[str, None]
    rerouted: bool
    effective_params: dict
    dropped_params: list
    cost_usd: Union[float, None]


class ChatAdapter(Protocol):
    id: str

    async def send(
        self, messages: list[dict[str, str]], params: Union[dict, None] = None
    ) -> ChatResponse: ...
