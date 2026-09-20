import asyncio

import pytest

from app import adapt_jobs


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    real_predicted_state = adapt_jobs.predicted_state
    monkeypatch.setattr(adapt_jobs, "provider_offline", lambda: False)
    monkeypatch.setattr(adapt_jobs, "predicted_state", lambda *_: {"level": 2.0, "page_help": 1})
    return real_predicted_state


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


def test_page_jump_replaces_stale_prefetch_before_it_consumes_model_capacity(monkeypatch):
    calls = []

    async def run():
        release = asyncio.Event()

        async def generate(user_id, doc_id, page_no, state):
            calls.append(page_no)
            await release.wait()

        monkeypatch.setattr(adapt_jobs, "generate", generate)
        jobs = adapt_jobs.AdaptPreparation(capacity=2)
        jobs.visit(1, 7, 1, 20)
        await asyncio.sleep(0)
        assert calls == [2]
        assert jobs.visit(1, 7, 10, 20) == "preparing"
        assert set(jobs.queue) == {(1, 7, 11), (1, 7, 12)}
        assert (1, 7, 3) not in jobs.pending
        release.set()
        await jobs.worker
        assert calls == [2, 11, 12]
        await jobs.close()

    asyncio.run(run())


def test_visiting_last_page_drops_only_that_readers_queued_pages(monkeypatch):
    calls = []

    async def generate(user_id, doc_id, page_no, state):
        calls.append((user_id, page_no))

    monkeypatch.setattr(adapt_jobs, "generate", generate)

    async def run():
        jobs = adapt_jobs.AdaptPreparation()
        jobs.visit(1, 7, 1, 20)
        jobs.visit(2, 7, 5, 20)
        assert jobs.visit(1, 7, 20, 20) == "idle"
        await jobs.worker
        assert calls == [(2, 6), (2, 7)]
        assert not jobs.pending
        await jobs.close()

    asyncio.run(run())


def test_expired_reader_windows_release_their_queued_work(monkeypatch):
    calls = []

    async def generate(user_id, doc_id, page_no, state):
        calls.append((user_id, page_no))

    monkeypatch.setattr(adapt_jobs, "generate", generate)

    async def run():
        jobs = adapt_jobs.AdaptPreparation(capacity=2)
        jobs.visit(1, 7, 1, 20)
        monkeypatch.setattr(adapt_jobs, "WINDOW_TTL", -1)
        assert jobs.visit(2, 7, 5, 20) == "preparing"
        await jobs.worker
        assert calls == [(2, 6), (2, 7)]
        await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("help_count,already_pressed", [(0, False), (2, False), (2, True), (3, False)])
def test_predicted_controls_match_real_click_without_mutating_progress(tmp_path, monkeypatch, _online,
                                                                      help_count, already_pressed):
    from app.config import settings
    from app.db import get_db, init_db
    from app.main import with_page_help
    from app.scoring import knobs

    monkeypatch.setattr(settings, "db_path", tmp_path / "prediction.db")
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO users(id,login,pw_hash) VALUES(1,'reader','test')")
        conn.execute("INSERT INTO user_state(user_id,level) VALUES(1,3)")
        conn.execute("INSERT INTO documents(id,title) VALUES(1,'Book')")
        conn.execute("INSERT INTO reading_sessions(id,user_id,doc_id,level) VALUES(1,1,1,3)")
        conn.executemany("INSERT INTO help_events(session_id,page_no,action,ts) VALUES(1,1,?,0)",
                         [(adapt_jobs.PAGE_SIMPLIFY_ACTION if already_pressed and index == 0 else "translate",)
                          for index in range(help_count)])
        state = dict(conn.execute("SELECT * FROM reading_sessions WHERE id=1").fetchone())

    predicted = _online(1, 1, 1)
    with get_db() as conn:
        assert dict(conn.execute("SELECT * FROM reading_sessions WHERE id=1").fetchone()) == state
        assert conn.execute("SELECT COUNT(*) FROM help_events").fetchone()[0] == help_count
        assert conn.execute("SELECT level FROM user_state WHERE user_id=1").fetchone()[0] == 3
    actual = with_page_help(state, 1, record=adapt_jobs.PAGE_SIMPLIFY_ACTION)
    assert predicted == actual
    assert knobs(predicted) == knobs(actual)
