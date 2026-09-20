"""Bounded, deduplicated page simplification prepared ahead of the reader."""
import asyncio
from collections import OrderedDict
from contextlib import suppress
import logging
import time

from .db import get_db
from .scoring import HELP_THRESHOLD, _advance

logger = logging.getLogger("kitapbu.adapt")

# The page button records one help event before it generates, so a prefetch must predict
# that same count: the help counter is part of the knobs and therefore of the cache key.
PAGE_SIMPLIFY_ACTION = "page_simplify"
WINDOW_TTL = 300


def provider_offline() -> bool:
    """Speculative generation is never worth a paid call while the model is unreachable."""
    from .llm.factory import get_provider

    try:
        return bool(get_provider().offline)
    except Exception:
        return True


def predicted_state(user_id: int, doc_id: int, page_no: int) -> dict | None:
    """The session state the reader's own request will carry; never starts a session."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM reading_sessions WHERE user_id=? AND doc_id=?", (user_id, doc_id)).fetchone()
        if row is None:
            return None
        count = conn.execute("SELECT COUNT(*) FROM help_events WHERE session_id=? AND page_no=?",
                             (row["id"], page_no)).fetchone()[0]
        pressed = conn.execute("SELECT 1 FROM help_events WHERE session_id=? AND page_no=? AND action=? LIMIT 1",
                               (row["id"], page_no, PAGE_SIMPLIFY_ACTION)).fetchone()
    count += 0 if pressed else 1
    crossed = not pressed and count == HELP_THRESHOLD
    # The third help request also nudges the session's vocabulary score. Predict
    # the same controls without recording help or changing anyone's progress.
    state = _advance(dict(row), "concrete", False, count_attempt=False) if crossed else dict(row)
    return {**state, "page_help": count, "hints_lowered": crossed}


async def generate(user_id: int, doc_id: int, page_no: int, state: dict) -> None:
    from .adapt import adapt_page

    await adapt_page(doc_id, page_no, user_id, state)


class AdaptPreparation:
    """Simplify the pages ahead so the cache is warm when the reader presses the button."""

    def __init__(self, *, capacity=8, retry_after=300, lookahead=2):
        self.queue = OrderedDict()
        self.capacity = capacity
        self.pending = set()
        self.finished = OrderedDict()
        self.windows = OrderedDict()
        self.worker = None
        self.retry_after = retry_after
        self.lookahead = lookahead
        self.closed = False

    def visit(self, user_id: int, doc_id: int, page_no: int, page_count: int) -> str:
        """Queue the next pages only: the visible one is requested by the reader directly."""
        if self.closed:
            return "closed"
        if provider_offline():
            return "offline"
        previous = {key for _, pages in self.windows.values() for key in pages}
        now = time.monotonic()
        for key, (visited, _) in list(self.windows.items()):
            if now - visited > WINDOW_TTL:
                del self.windows[key]
        window = [(user_id, doc_id, number)
                  for number in range(page_no + 1, min(page_count, page_no + self.lookahead) + 1)]
        self.windows[(user_id, doc_id)] = (now, window)
        self.windows.move_to_end((user_id, doc_id))
        while len(self.windows) > 32:
            self.windows.popitem(last=False)
        priorities = {key: distance for _, pages in self.windows.values()
                      for distance, key in enumerate(pages)}
        # Page jumps must free capacity immediately. Keep an already running job,
        # but don't spend the model's next slots on pages the reader passed.
        for key in list(self.queue):
            if key in previous and key not in priorities:
                del self.queue[key]
                self.pending.discard(key)
            elif key in priorities:
                self.queue[key] = priorities[key]
        states = [self.schedule(*key, priority=distance) for distance, key in enumerate(window)]
        return states[0] if states else "idle"

    def schedule(self, user_id: int, doc_id: int, page_no: int, *, priority=0) -> str:
        """Never wait for inference and never queue the same page twice for the same reader."""
        key = (user_id, doc_id, page_no)
        if key in self.pending:
            if key in self.queue:
                self.queue[key] = min(self.queue[key], priority)
            return "preparing"
        previous = self.finished.get(key)
        if previous is not None and time.monotonic() - previous < self.retry_after:
            return "done"
        if self.closed or len(self.queue) >= self.capacity:
            return "deferred"
        self.queue[key] = priority
        self.pending.add(key)
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run(), name="adapt-preparation")
        return "preparing"

    async def _run(self):
        while self.queue:
            key = min(self.queue, key=self.queue.get)
            del self.queue[key]
            try:
                if provider_offline():
                    continue
                state = predicted_state(*key)
                if state is not None:
                    await generate(*key, state)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Page prefetch failed for %s/%s", key[1], key[2])
            finally:
                self.pending.discard(key)
                self.finished[key] = time.monotonic()
                self.finished.move_to_end(key)
                while len(self.finished) > 256:
                    self.finished.popitem(last=False)

    async def close(self):
        self.closed = True
        if self.worker is not None:
            self.worker.cancel()
            with suppress(asyncio.CancelledError):
                await self.worker
        self.pending.clear()
        self.queue.clear()

    def forget_document(self, doc_id: int):
        """Drop speculative work after an owner deletes an uploaded document."""
        for key in list(self.queue):
            if key[1] == doc_id:
                self.queue.pop(key, None)
                self.pending.discard(key)
        for key in list(self.finished):
            if key[1] == doc_id:
                self.finished.pop(key, None)
        for key in list(self.windows):
            if key[1] == doc_id:
                self.windows.pop(key, None)
