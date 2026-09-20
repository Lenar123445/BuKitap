"""Bounded, deduplicated quiz preparation owned by the application lifespan."""
import asyncio
from collections import OrderedDict
from contextlib import suppress
import logging
import time

from .quiz import ensure_questions, load_questions

logger = logging.getLogger("kitapbu.quiz")
ALL_AXES = {"concrete", "gist", "grammar"}


class QuizPreparation:
    def __init__(self, *, capacity=32, retry_after=300):
        self.queue = OrderedDict()
        self.capacity = capacity
        self.pending = set()
        self.finished = OrderedDict()
        self.windows = OrderedDict()
        self.worker = None
        self.retry_after = retry_after
        self.closed = False

    def visit(self, user_id: int, doc_id: int, page_no: int, page_count: int) -> str:
        """Prioritize the visible page and keep only two speculative pages per reader."""
        previous = {key for _, pages in self.windows.values() for key in pages}
        now = time.monotonic()
        for key, (visited, _) in list(self.windows.items()):
            if now - visited > 300:
                del self.windows[key]
        window = [(doc_id, number) for number in range(page_no, min(page_count, page_no + 2) + 1)]
        self.windows[(user_id, doc_id)] = (now, window)
        self.windows.move_to_end((user_id, doc_id))
        while len(self.windows) > 32:
            self.windows.popitem(last=False)
        priorities = {}
        for _, pages in self.windows.values():
            for distance, key in enumerate(pages):
                priorities[key] = min(priorities.get(key, 3), distance)
        for key in list(self.queue):
            if key in previous and key not in priorities:
                del self.queue[key]
                self.pending.discard(key)
            elif key in priorities:
                self.queue[key] = priorities[key]
        state = self.schedule(doc_id, page_no)
        for key in window[1:]:
            self.schedule(*key, priority=priorities[key])
        return state

    def schedule(self, doc_id: int, page_no: int, *, priority=0) -> str:
        """Never wait for inference. Only the authorized routes call this method."""
        key = (doc_id, page_no)
        existing = load_questions(*key)
        if {q["axis"] for q in existing} == ALL_AXES:
            return "ready"
        if key in self.pending:
            if key in self.queue:
                self.queue[key] = min(self.queue[key], priority)
            return "preparing"
        previous = self.finished.get(key)
        if previous and time.monotonic() - previous[0] < self.retry_after:
            return previous[1]
        if self.closed or self.capacity <= 0:
            return "deferred"
        if len(self.queue) >= self.capacity:
            # A newly visible page must not wait behind a full queue of
            # speculative pages. Preserve equally urgent readers' work.
            victim = max(self.queue, key=self.queue.get)
            if self.queue[victim] <= priority:
                return "deferred"
            del self.queue[victim]
            self.pending.discard(victim)
        self.queue[key] = priority
        self.pending.add(key)
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run(), name="quiz-preparation")
        return "preparing"

    async def _run(self):
        while self.queue:
            key = min(self.queue, key=self.queue.get)
            del self.queue[key]
            state = "unavailable"
            try:
                questions = await ensure_questions(*key)
                state = "ready" if {q["axis"] for q in questions} == ALL_AXES else "partial" if questions else "unavailable"
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Quiz preparation failed for page %s/%s", *key)
            finally:
                self.pending.discard(key)
                self.finished[key] = (time.monotonic(), state)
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
            if key[0] == doc_id:
                self.queue.pop(key, None)
                self.pending.discard(key)
        for key in list(self.finished):
            if key[0] == doc_id:
                self.finished.pop(key, None)
        for key in list(self.windows):
            if key[1] == doc_id:
                self.windows.pop(key, None)
