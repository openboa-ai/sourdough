"""Deterministic `$0` scripted `LlmGateway` fake for unit, flow, and Loop-1 offline evals."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from sourdough.foundation.ports import (
    LlmRequest,
    LlmResponse,
    StreamDeltaCallback,
)

if TYPE_CHECKING:
    from sourdough.foundation.types import CancellationToken

type ScriptedResponder = Callable[[LlmRequest], LlmResponse]


class ScriptedLlmGateway:
    """Offline `$0` scripted `LlmGateway` recording every request for assertions."""

    def __init__(
        self,
        responses: Sequence[LlmResponse] = (),
        *,
        responder: ScriptedResponder | None = None,
        estimated_call_max_micros: int = 100_000,
    ) -> None:
        """Initialize scripted LLM gateway with queued responses or dynamic callback."""
        self._queue: deque[LlmResponse] = deque(responses)
        self._responder = responder
        self._estimated_max = estimated_call_max_micros
        self.requests: list[LlmRequest] = []

    def push(self, response: LlmResponse) -> None:
        """Append another scripted response to the queue."""
        self._queue.append(response)

    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        """Return deterministic pre-dispatch reservation ceiling."""
        _ = request
        return self._estimated_max

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        """Return next scripted response and stream its text chunks to `on_delta`."""
        self.requests.append(request)
        if cancel_token is not None and cancel_token.is_cancelled:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=10,
                output_tokens=0,
                cost_micros=100,
                aborted=True,
            )
        if self._responder is not None:
            resp = self._responder(request)
        elif self._queue:
            resp = self._queue.popleft()
        else:
            resp = LlmResponse(
                text="Done.",
                tool_calls=(),
                input_tokens=50,
                output_tokens=10,
                cost_micros=500,
            )
        if on_delta is not None and resp.text:
            for idx in range(0, len(resp.text), 16):
                await on_delta(resp.text[idx : idx + 16])
        return resp
