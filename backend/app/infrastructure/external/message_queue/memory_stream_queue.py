"""In-memory MessageQueue implementation (Redis Stream compatible).

Used as a transparent fallback when Redis is unavailable — e.g. the
configured Redis Cloud endpoint's DNS record no longer exists. Streams with
the same name share state via a module-level registry, mirroring how named
Redis streams behave for all clients within one process.

Semantics mirrored from RedisStreamQueue:
  - put()    → append, return "<ms>-<seq>" id
  - get()    → read first message AFTER start_id ("0" = earliest, "$" =
               latest at call time), optional block_ms polling
  - pop()    → read + remove first message
  - get_range / get_latest_id / clear / is_empty / size / delete_message
"""

import asyncio
import itertools
import time
from typing import Any, AsyncGenerator, Optional, Tuple

from app.domain.external.message_queue import MessageQueue

_MAX_STREAM_LEN = 1000


class MemoryStreamQueue(MessageQueue):
    """In-memory stream queue keyed by stream name (process-wide shared)."""

    _registry: dict = {}
    _seq = itertools.count(1)

    def __init__(self, stream_name: str):
        self._stream_name = stream_name
        if stream_name not in MemoryStreamQueue._registry:
            MemoryStreamQueue._registry[stream_name] = {
                "messages": [],  # list of (id, {"data": payload})
            }
        self._state = MemoryStreamQueue._registry[stream_name]

    # ── helpers ───────────────────────────────────────────────────────────
    @staticmethod
    def _id_key(stream_id: Any):
        """Parse "<ms>-<seq>" into a comparable tuple; fallbacks → (0, 0)."""
        try:
            ms, seq = str(stream_id).split("-", 1)
            return (int(ms), int(seq))
        except Exception:
            return (0, 0)

    def _read_after(self, start_id: Any) -> Optional[Tuple[str, Any]]:
        """Return the first (id, payload) strictly after start_id, if any."""
        messages = self._state["messages"]
        if not messages:
            return None
        if str(start_id) == "$":
            return None  # "$" means "latest at call time" → nothing yet
        key = self._id_key(start_id)
        for mid, data in messages:
            if self._id_key(mid) > key:
                return mid, data.get("data")
        return None

    # ── MessageQueue protocol ─────────────────────────────────────────────
    async def put(self, message: Any) -> str:
        message_id = f"{int(time.time() * 1000)}-{next(MemoryStreamQueue._seq)}"
        messages = self._state["messages"]
        messages.append((message_id, {"data": message}))
        if len(messages) > _MAX_STREAM_LEN:
            del messages[: len(messages) - _MAX_STREAM_LEN]
        return message_id

    async def get(
        self, start_id: str = "0", block_ms: Optional[int] = None
    ) -> Tuple[str, Any]:
        deadline = None
        if block_ms:
            deadline = time.monotonic() + max(block_ms, 0) / 1000.0
        while True:
            found = self._read_after(start_id)
            if found:
                return found
            if deadline is None or time.monotonic() >= deadline:
                return None, None
            await asyncio.sleep(min(0.15, max(deadline - time.monotonic(), 0.01)))

    async def pop(self) -> Tuple[str, Any]:
        messages = self._state["messages"]
        if not messages:
            return None, None
        mid, data = messages.pop(0)
        return mid, data.get("data")

    async def get_range(
        self,
        start_id: str = "-",
        end_id: str = "+",
        count: int = 100,
    ) -> AsyncGenerator[Tuple[str, Any], None]:
        messages = self._state["messages"]
        start_key = self._id_key("0") if str(start_id) == "-" else self._id_key(start_id)
        end_key = None if str(end_id) == "+" else self._id_key(end_id)
        emitted = 0
        for mid, data in messages:
            if emitted >= count:
                break
            k = self._id_key(mid)
            if k < start_key or (end_key is not None and k > end_key):
                continue
            emitted += 1
            yield mid, data.get("data")

    async def get_latest_id(self) -> str:
        messages = self._state["messages"]
        return messages[-1][0] if messages else "0"

    async def clear(self) -> None:
        self._state["messages"].clear()

    async def is_empty(self) -> bool:
        return await self.size() == 0

    async def size(self) -> int:
        return len(self._state["messages"])

    async def delete_message(self, message_id: str) -> bool:
        messages = self._state["messages"]
        for idx, (mid, _data) in enumerate(messages):
            if mid == message_id:
                del messages[idx]
                return True
        return False
