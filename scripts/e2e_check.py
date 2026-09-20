"""Repeatable end-to-end check of the reader pipeline against the live model.

Run:  cd /tmp/bukitap-v2 && .venv/bin/python scripts/e2e_check.py
Flags: --only 1,2,3,4,5   --fast (one page per document)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

LIVE_ENV = {
    "AI_TOKEN_ACTIVE": "true",
    "EMBEDDINGS_ENABLED": "true",
    "EMBEDDING_MODEL": ".runtime/models/LaBSE",
}
for key, value in LIVE_ENV.items():
    os.environ.setdefault(key, value)

import asyncio  # noqa: E402

SENTENCE = "Ә китаптагы урманда кояш балкый."
OUT = Path("/tmp/claude-e2e")
OUT.mkdir(parents=True, exist_ok=True)


def hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78, flush=True)


def db():
    conn = sqlite3.connect("data/app.db")
    conn.row_factory = sqlite3.Row
    return conn


def state_at(level: float) -> dict:
    return {"level": level, "rate_concrete": 0.5, "rate_gist": 0.5, "rate_grammar": 0.5, "page_help": 0}


def changed_lines(before: str, after: str) -> list[tuple[str, str]]:
    a, b = before.split("\n"), after.split("\n")
    return [(x, y) for x, y in zip(a, b) if x.strip() != y.strip()]


# ---------------------------------------------------------------- 1. pages

async def check_pages(fast: bool) -> None:
    from app.adapt import adapt_page
    from app.llm.factory import effective_provider, effective_model

    hr("1. ПРОСТОЕ УПРОЩЕНИЕ СТРАНИЦЫ (adapt_page) — provider=%s model=%s"
       % (effective_provider(), effective_model()))
    with db() as conn:
        docs = [dict(r) for r in conn.execute(
            "SELECT id,title,is_demo FROM documents WHERE is_demo=1 OR lower(title) IN ('shurale','daflja') "
            "GROUP BY title ORDER BY is_demo DESC, id")]
        pages = {d["id"]: [r[0] for r in conn.execute(
            "SELECT page_no FROM pages WHERE doc_id=? ORDER BY page_no", (d["id"],))] for d in docs}

    user_id = 900001
    for doc in docs:
        numbers = pages[doc["id"]][:1] if fast else pages[doc["id"]]
        if not doc["is_demo"]:
            numbers = numbers[:1]
        for level in (1.0, 3.0):
            started = time.monotonic()
            results = []
            for page_no in numbers:
                try:
                    res = await adapt_page(doc["id"], page_no, user_id, state_at(level))
                except Exception as exc:  # report, never hide
                    results.append({"page": page_no, "error": repr(exc)})
                    continue
                results.append({"page": page_no, "res": res})
            elapsed = time.monotonic() - started
            ok = [r for r in results if "res" in r]
            changed = [r for r in ok if r["res"]["text"] != r["res"]["original"]]
            nlines = sum(len(changed_lines(r["res"]["original"], r["res"]["text"])) for r in changed)
            print(f'\ndoc {doc["id"]} "{doc["title"]}" level={level}  pages={len(numbers)} '
                  f'changed={len(changed)} changed_lines={nlines} wall={elapsed:.1f}s')
            for r in results:
                if "error" in r:
                    print(f'  page {r["page"]}: EXCEPTION {r["error"]}')
                    continue
                res = r["res"]
                print(f'  page {r["page"]}: validated={res["validated"]} mode={res["mode"]} '
                      f'fail_stage={res["fail_stage"]} cached={res["cached"]} msg={res["message"][:70]}')
            shown = 0
            for r in changed:
                for before, after in changed_lines(r["res"]["original"], r["res"]["text"]):
                    if shown >= 3:
                        break
                    print(f'    - было : {before}')
                    print(f'      стало: {after}')
                    shown += 1
                if shown >= 3:
                    break
            if not changed:
                print("    (ни одна строка не изменилась)")


# ------------------------------------------------------------- 2. comment

async def check_comment() -> None:
    from app.adapt import adapt_text
    from app.analyze import PARAGRAPH_RE

    hr("2. КОММЕНТАРИЙ ЧИТАТЕЛЯ (adapt_text selection=True, comment=...)")
    with db() as conn:
        row = conn.execute("SELECT doc_id,page_no,raw_text FROM pages WHERE raw_text LIKE ? ORDER BY doc_id LIMIT 1",
                           ("%" + SENTENCE + "%",)).fetchone()
    if row is None:
        print("НЕ НАЙДЕНО: предложение отсутствует в data/app.db")
        return
    text = row["raw_text"]
    start = text.index(SENTENCE)
    match = next(m for m in PARAGRAPH_RE.finditer(text)
                 if m.start() <= start and m.start() + len(m.group().rstrip()) >= start + len(SENTENCE))
    paragraph = match.group().rstrip()
    print(f'doc={row["doc_id"]} page={row["page_no"]} offset_in_page={start} '
          f'offset_in_paragraph={start - match.start()}')
    print(f"paragraph: {paragraph}")
    trace: list[dict] = []
    started = time.monotonic()
    res = await adapt_text(SENTENCE, state_at(2.0), comment="не понял слово балкый", context=paragraph,
                           selection=True, context_start=start - match.start(), trace=trace)
    print(f"wall={time.monotonic() - started:.1f}s")
    print(f'source  : {SENTENCE}')
    print(f'answer  : {res["text"]}')
    print(f'DIFFERS FROM SOURCE: {res["text"] != SENTENCE}')
    print(f'validated={res["validated"]} mode={res["mode"]} engine={res["engine"]} '
          f'attempts={res["attempts"]} fail_stage={res["fail_stage"]} reason={res["reason_code"]}')
    print(f'message : {res["message"]}')
    print(f'comment_explanation: {res.get("comment_explanation")!r}')
    print(f'glosses : {json.dumps(res["glosses"], ensure_ascii=False)[:400]}')
    print("trace:")
    for item in trace:
        if "raw_output" in item:
            print(f'  [{item["engine"]}] RAW -> {item["raw_output"]!r}')
        else:
            print(f'  [{item["engine"]}] cand={item["candidate"]!r} validated={item["validated"]} '
                  f'gate={item["fail_stage"]} msg={item["message"]}')
    rejected = [i for i in trace if i.get("validated") is False]
    print(f'ОТКЛОНЕНО ВОРОТАМИ: {[(i["fail_stage"], i["message"]) for i in rejected] or "ничего"}')


# ---------------------------------------------------------------- 3. quiz

async def check_quiz() -> None:
    from app.quiz import ensure_questions, load_questions

    hr("3. ВОПРОСЫ К СТРАНИЦЕ (quiz.ensure_questions)")
    with db() as conn:
        target = None
        for r in conn.execute("SELECT doc_id,page_no FROM pages ORDER BY doc_id,page_no"):
            if not conn.execute("SELECT 1 FROM quiz_questions WHERE doc_id=? AND page_no=? LIMIT 1",
                                (r["doc_id"], r["page_no"])).fetchone():
                target = (r["doc_id"], r["page_no"])
                break
    if target is None:
        print("У всех страниц уже есть вопросы — беру первую и перегенерирую не буду.")
        return
    doc_id, page_no = target
    print(f"page without questions: doc={doc_id} page={page_no}")
    started = time.monotonic()
    questions = await ensure_questions(doc_id, page_no)
    print(f"wall={time.monotonic() - started:.1f}s  questions={len(questions)}")
    print(f"axes: {[q.get('axis') for q in questions]}")
    for q in questions:
        print(f'\n  axis={q.get("axis")} generated_by={q.get("generated_by")} correct_id={q.get("correct_id")}')
        print(f'  Q: {q.get("prompt")}')
        for option in q.get("options") or []:
            mark = " <= ПРАВИЛЬНЫЙ" if option.get("id") == q.get("correct_id") else ""
            print(f'     [{option.get("id")}] {option.get("text")}{mark}')
        if q.get("explanation"):
            print(f'  explanation: {q["explanation"]}')
    print(f"\nstored in db: {len(load_questions(doc_id, page_no))}")


# --------------------------------------------------------------- 4. cache

async def check_cache() -> None:
    from app.adapt import adapt_page
    import app.adapt_jobs as adapt_jobs

    hr("4. КЕШ И ПРЕДГЕНЕРАЦИЯ")
    with db() as conn:
        doc_id, page_no = conn.execute(
            "SELECT doc_id,page_no FROM pages WHERE doc_id=(SELECT MIN(id) FROM documents WHERE is_demo=1) "
            "ORDER BY page_no LIMIT 1").fetchone()

    user_a, user_b = 900001, 900002
    t0 = time.monotonic()
    first = await adapt_page(doc_id, page_no, user_a, state_at(2.0))
    t1 = time.monotonic()
    second = await adapt_page(doc_id, page_no, user_a, state_at(2.0))
    t2 = time.monotonic()
    other = await adapt_page(doc_id, page_no, user_b, state_at(2.0))
    t3 = time.monotonic()
    print(f"doc={doc_id} page={page_no} level=2.0")
    print(f'1st  user={user_a}: cached={first["cached"]} validated={first["validated"]} '
          f'id={first.get("adaptation_id")} wall={t1 - t0:.2f}s')
    print(f'2nd  user={user_a}: cached={second["cached"]} validated={second["validated"]} '
          f'id={second.get("adaptation_id")} wall={t2 - t1:.2f}s')
    print(f'other user={user_b}: cached={other["cached"]} validated={other["validated"]} '
          f'id={other.get("adaptation_id")} wall={t3 - t2:.2f}s')
    print(f'SAME TEXT across users: {second["text"] == other["text"]}')
    print(f'CACHE HIT 2nd: {second["cached"]}   CROSS-USER HIT: {other["cached"]}')
    if not first["validated"]:
        print("ВНИМАНИЕ: первая генерация не прошла валидацию — строка сохранена как validated=0, "
              "общий кеш по ней не работает (fallback только для своего user_id).")

    # queueing: no model calls, the generator is replaced.
    calls: list[tuple] = []

    async def fake_generate(user_id, doc, page, state):
        calls.append((user_id, doc, page))
        await asyncio.sleep(0)

    original_generate, original_offline, original_state = (
        adapt_jobs.generate, adapt_jobs.provider_offline, adapt_jobs.predicted_state)
    adapt_jobs.generate = fake_generate
    adapt_jobs.provider_offline = lambda: False
    adapt_jobs.predicted_state = lambda *a: state_at(2.0)
    try:
        prep = adapt_jobs.AdaptPreparation()
        status = prep.visit(user_a, doc_id, 1, page_count=5)
        queued = sorted(prep.queue)
        again = prep.visit(user_a, doc_id, 1, page_count=5)
        print(f"\nAdaptPreparation.visit(page=1,count=5) -> {status}; queued={queued}")
        print(f"same visit again -> {again}; queue now={sorted(prep.queue)}")
        print(f'LOOKAHEAD OK (queues pages 2,3 and not 1): '
              f'{queued == [(user_a, doc_id, 2), (user_a, doc_id, 3)]}')
        dup = prep.schedule(user_a, doc_id, 2)
        print(f'schedule() for an already queued page -> {dup!r}; queue size={len(prep.queue)} (no duplicate)')
        await prep.close()
        prep2 = adapt_jobs.AdaptPreparation()
        prep2.visit(user_a, doc_id, 1, page_count=5)
        await asyncio.sleep(0.2)
        print(f"after worker ran: generate calls={calls} pending={prep2.pending} queue={dict(prep2.queue)}")
        repeat = prep2.schedule(user_a, doc_id, 2)
        print(f'schedule() again after completion -> {repeat!r} (retry_after={prep2.retry_after}s), '
              f'total generate calls={len(calls)}')
        print(f"NO DOUBLE QUEUE: {len(calls) == len(set(calls))}")
        await prep2.close()
    finally:
        adapt_jobs.generate, adapt_jobs.provider_offline, adapt_jobs.predicted_state = (
            original_generate, original_offline, original_state)


# ---------------------------------------------------------------- 5. http

def check_http() -> None:
    import httpx

    hr("5. HTTP (uvicorn :8771, mock provider)")
    env = {**os.environ, "LLM_PROVIDER": "mock", "AI_TOKEN_ACTIVE": "false", "AI_API_TOKEN": "",
           "EMBEDDINGS_ENABLED": "false"}
    log = open(OUT / "uvicorn.log", "w")
    proc = subprocess.Popen([str(ROOT / ".venv/bin/python"), "-m", "uvicorn", "app.main:app",
                             "--port", "8771", "--host", "127.0.0.1"],
                            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:8771"
    try:
        for _ in range(120):
            try:
                httpx.get(base + "/health", timeout=2)
                break
            except Exception:
                time.sleep(0.5)
        else:
            print("СЕРВЕР НЕ ПОДНЯЛСЯ, см. /tmp/claude-e2e/uvicorn.log")
            return
        with httpx.Client(base_url=base, timeout=120, follow_redirects=True) as client:
            root = client.get("/")
            print(f"GET /                      -> {root.status_code} ({len(root.text)} bytes)")
            with db() as conn:
                demo_id = conn.execute("SELECT MIN(id) FROM documents WHERE is_demo=1").fetchone()[0]
            reader = client.get(f"/read/{demo_id}")
            print(f"GET /read/{demo_id}                -> {reader.status_code} ({len(reader.text)} bytes)")
            token = (re.search(r'name="csrf-token" content="([^"]+)"', reader.text) or [None, ""])[1]
            print(f"csrf token from meta       -> {token[:12]}... ({len(token)} chars)")
            status = client.get("/api/status")
            print(f"GET /api/status            -> {status.status_code} {json.dumps(status.json(), ensure_ascii=False)[:260]}")
            headers = {"X-CSRF-Token": token}
            adapt = client.post(f"/api/pages/{demo_id}/1/adapt", headers=headers)
            body = adapt.json() if adapt.headers.get("content-type", "").startswith("application/json") else adapt.text
            print(f"POST /api/pages/{demo_id}/1/adapt  -> {adapt.status_code} "
                  f'validated={body.get("validated") if isinstance(body, dict) else body} '
                  f'cached={body.get("cached") if isinstance(body, dict) else ""}')
            page = client.get(f"/api/pages/{demo_id}/1")
            print(f"GET /api/pages/{demo_id}/1        -> {page.status_code} keys={list(page.json())}")
            with db() as conn:
                text = conn.execute("SELECT raw_text FROM pages WHERE doc_id=? AND page_no=1",
                                    (demo_id,)).fetchone()[0]
            word = "балкый" if "балкый" in text else text.split()[0]
            start = text.index(word)
            payload = {"doc_id": demo_id, "page_no": 1, "action": "comment",
                       "selection": {"start": start, "end": start + len(word), "text": word},
                       "sentence": text[:200], "paragraph": text[:400],
                       "comment": "не понял слово балкый"}
            sel = client.post("/api/selection", headers=headers, json=payload)
            print(f"POST /api/selection comment-> {sel.status_code} {json.dumps(sel.json(), ensure_ascii=False)[:300]}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        print(f"uvicorn stopped (exit={proc.returncode}); log at {OUT / 'uvicorn.log'}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="1,2,3,4,5")
    parser.add_argument("--fast", action="store_true")
    args = parser.parse_args()
    wanted = {s.strip() for s in args.only.split(",")}
    from app.db import init_db
    init_db()
    started = time.monotonic()
    if "1" in wanted:
        await check_pages(args.fast)
    if "2" in wanted:
        await check_comment()
    if "3" in wanted:
        await check_quiz()
    if "4" in wanted:
        await check_cache()
    if "5" in wanted:
        check_http()
    print(f"\nTOTAL {time.monotonic() - started:.1f}s")


if __name__ == "__main__":
    asyncio.run(main())
