import asyncio

from app import quiz_jobs


def test_visiting_prepares_current_and_two_ahead_without_duplicate_inference(monkeypatch):
    monkeypatch.setattr(quiz_jobs, "load_questions", lambda *_: [])
    calls = []
    async def run():
        release = asyncio.Event()
        async def ensure(doc, page):
            calls.append((doc, page))
            await release.wait()
            return [{"axis": "grammar"}]
        monkeypatch.setattr(quiz_jobs, "ensure_questions", ensure)
        jobs = quiz_jobs.QuizPreparation()
        assert jobs.visit(1, 7, 1, 5) == "preparing"
        assert jobs.visit(2, 7, 1, 5) == "preparing"
        await asyncio.sleep(0)
        assert calls == [(7, 1)]
        assert set(jobs.queue) == {(7, 2), (7, 3)}
        release.set()
        await jobs.worker
        assert calls == [(7, 1), (7, 2), (7, 3)]
        assert jobs.schedule(7, 1) == "partial"
        assert len(calls) == 3  # Polling during cooldown does not restart rejected generations.
        await jobs.close()
    asyncio.run(run())


def test_fast_page_jump_drops_stale_work_and_prioritizes_new_visible_page(monkeypatch):
    monkeypatch.setattr(quiz_jobs, "load_questions", lambda *_: [])
    calls = []
    async def run():
        release = asyncio.Event()
        async def ensure(doc, page):
            calls.append(page)
            await release.wait()
            return []
        monkeypatch.setattr(quiz_jobs, "ensure_questions", ensure)
        jobs = quiz_jobs.QuizPreparation()
        jobs.visit(1, 7, 1, 10)
        await asyncio.sleep(0)  # Page 1 is already running and is allowed to finish.
        jobs.visit(1, 7, 5, 10)
        assert set(jobs.queue) == {(7, 5), (7, 6), (7, 7)}
        # Another reader's visible page outranks the first reader's speculative pages.
        jobs.visit(2, 7, 9, 10)
        release.set()
        await jobs.worker
        assert calls[:3] == [1, 5, 9]
        assert 2 not in calls and 3 not in calls
        assert len(calls) == len(set(calls))
        await jobs.close()
    asyncio.run(run())


def test_bounded_queue_cancellation_and_cached_questions(monkeypatch):
    monkeypatch.setattr(quiz_jobs, "load_questions", lambda doc, page:
        [{"axis": axis} for axis in quiz_jobs.ALL_AXES] if page == 4 else [])
    async def ensure(*_):
        await asyncio.Event().wait()
    monkeypatch.setattr(quiz_jobs, "ensure_questions", ensure)
    async def run():
        jobs = quiz_jobs.QuizPreparation(capacity=1)
        assert jobs.schedule(1, 4) == "ready"
        assert jobs.worker is None
        assert jobs.schedule(1, 1) == "preparing"
        assert jobs.schedule(1, 2) == "deferred"
        await asyncio.sleep(0)
        await jobs.close()
        assert jobs.worker.done() and not jobs.pending and not jobs.queue
    asyncio.run(run())


def test_visible_page_evicts_speculative_work_from_a_full_queue(monkeypatch):
    monkeypatch.setattr(quiz_jobs, "load_questions", lambda *_: [])
    calls = []

    async def ensure(doc, page):
        calls.append(page)
        return []

    monkeypatch.setattr(quiz_jobs, "ensure_questions", ensure)

    async def run():
        jobs = quiz_jobs.QuizPreparation(capacity=2)
        assert jobs.schedule(1, 2, priority=1) == "preparing"
        assert jobs.schedule(1, 3, priority=2) == "preparing"
        assert jobs.schedule(1, 9) == "preparing"
        assert set(jobs.queue) == {(1, 2), (1, 9)}
        assert (1, 3) not in jobs.pending
        assert jobs.schedule(1, 4, priority=1) == "deferred"
        await jobs.worker
        assert calls == [9, 2]
        # Eviction must not leave a stale pending entry that prevents a later visit.
        assert jobs.schedule(1, 3) == "preparing"
        await jobs.worker
        assert calls == [9, 2, 3]
        await jobs.close()

    asyncio.run(run())


def test_full_queue_preserves_another_readers_visible_page(monkeypatch):
    monkeypatch.setattr(quiz_jobs, "load_questions", lambda *_: [])

    async def run():
        jobs = quiz_jobs.QuizPreparation(capacity=1)
        assert jobs.schedule(1, 1) == "preparing"
        assert jobs.schedule(2, 1) == "deferred"
        assert list(jobs.queue) == [(1, 1)]
        await jobs.close()
        assert quiz_jobs.QuizPreparation(capacity=0).schedule(1, 1) == "deferred"

    asyncio.run(run())
