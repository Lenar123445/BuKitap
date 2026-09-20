import asyncio

import pytest

from app import adapt_jobs


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    monkeypatch.setattr(adapt_jobs, "provider_offline", lambda: False)
    monkeypatch.setattr(adapt_jobs, "predicted_state", lambda *_: {"level": 2.0, "page_help": 1})


def test_visit_prepares_two_pages_ahead_once_per_reader(monkeypatch):
    calls = []

    async def run():
        release = asyncio.Event()

        async def generate(user_id, doc_id, page_no, state):
            calls.append((user_id, doc_id, page_no))
            await release.wait()

        monkeypatch.setattr(adapt_jobs, "generate", generate)
        jobs = adapt_jobs.AdaptPreparation()
        assert jobs.visit(1, 7, 1, 5) == "preparing"
        await asyncio.sleep(0)
        # The visible page is requested by the reader; only the two ahead are speculative.
        assert calls == [(1, 7, 2)]
        assert set(jobs.queue) == {(1, 7, 3)}
        assert jobs.visit(1, 7, 1, 5) == "preparing"
        assert set(jobs.queue) == {(1, 7, 3)}
        release.set()
        await jobs.worker
        assert calls == [(1, 7, 2), (1, 7, 3)]
        assert jobs.visit(1, 7, 1, 5) == "done"
        assert len(calls) == 2
        await jobs.close()

    asyncio.run(run())


def test_last_page_and_offline_provider_queue_nothing(monkeypatch):
    async def generate(*_):
        raise AssertionError("prefetch must not run")

    monkeypatch.setattr(adapt_jobs, "generate", generate)
    jobs = adapt_jobs.AdaptPreparation()
    assert jobs.visit(1, 7, 5, 5) == "idle"
    monkeypatch.setattr(adapt_jobs, "provider_offline", lambda: True)
    assert jobs.visit(1, 7, 1, 5) == "offline"
    assert not jobs.queue and jobs.worker is None


def test_failing_generation_does_not_kill_the_worker(monkeypatch):
    calls = []

    async def generate(user_id, doc_id, page_no, state):
        calls.append(page_no)
        if page_no == 2:
            raise RuntimeError("model refused")

    monkeypatch.setattr(adapt_jobs, "generate", generate)

    async def run():
        jobs = adapt_jobs.AdaptPreparation()
        jobs.visit(1, 7, 1, 5)
        await jobs.worker
        assert calls == [2, 3]
        assert not jobs.pending and not jobs.queue
        await jobs.close()

    asyncio.run(run())


def test_close_stops_the_worker(monkeypatch):
    async def generate(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(adapt_jobs, "generate", generate)

    async def run():
        jobs = adapt_jobs.AdaptPreparation(capacity=1)
        assert jobs.schedule(1, 7, 2) == "preparing"
        assert jobs.schedule(1, 7, 3) == "deferred"
        await asyncio.sleep(0)
        await jobs.close()
        assert jobs.worker.done() and not jobs.pending and not jobs.queue
        assert jobs.visit(1, 7, 1, 5) == "closed"

    asyncio.run(run())
