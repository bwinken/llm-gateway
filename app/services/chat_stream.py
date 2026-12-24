"""
What the two cloud stream translators share: a downstream's stream turned
into OpenAI chat-completion chunks.

``ResponsesToChatStreamTranslator`` (Azure) and ``ConverseToChatStreamTranslator``
(Bedrock) read different events, and each keeps its own ``handle_event`` and
its own reading of an error. The chunks they emit, the first and the last one
and the counters are the same, and are here.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Iterator


class ChatChunkStream:
    """The chunks and the running counts of one translated stream."""

    def __init__(self, model_alias: str):
        self.model_alias = model_alias
        self.chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.finish_reason: str | None = None
        self.emitted_text_chars = 0
        self.emitted_reasoning_chars = 0
        self._next_tool_index = 0
        # Diagnostics: the event types seen (with a counter) and any error
        # payload sent mid-stream, so the proxy can surface a meaningful error
        # to the client instead of an empty stream that ended normally.
        self.event_type_counts: dict[str, int] = {}
        self.error_payloads: list[dict[str, Any]] = []

    def _chunk(
        self,
        delta: dict[str, Any] | None = None,
        finish_reason: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        choice = {"index": 0, "delta": delta or {}, "finish_reason": finish_reason}
        chunk: dict[str, Any] = {
            "id": self.chunk_id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model_alias,
            "choices": [choice],
        }
        if usage is not None:
            chunk["usage"] = usage
        return chunk

    def start(self) -> Iterator[dict[str, Any]]:
        yield self._chunk(delta={"role": "assistant", "content": ""})

    def finish(self) -> Iterator[dict[str, Any]]:
        usage_payload: dict[str, Any] = {
            "prompt_tokens": self.input_tokens,
            "completion_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
        }
        if self.cached_tokens:
            usage_payload["prompt_tokens_details"] = {"cached_tokens": self.cached_tokens}
        yield self._chunk(
            delta={},
            finish_reason=self.finish_reason or "stop",
            usage=usage_payload,
        )
