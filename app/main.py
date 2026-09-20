"""HTTP routes and application lifecycle for KITAPBU."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import logging
import math
from pathlib import Path
import sqlite3
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import auth
from app.account_schema import DEFAULT_GENRE, GENRES, is_adult, split_genres
from app.config import ROOT, settings
from app.db import get_db, init_db
from app.demo import seed_demo

logger = logging.getLogger("kitapbu")
templates = Jinja2Templates(directory=str(ROOT / "app/templates"))
UPLOAD_PROCESSING_TIMEOUT = 80
UPLOAD_TIMEOUT_MESSAGE = "Обработка документа заняла слишком много времени. Разделите его на несколько файлов или загрузите меньше фотографий."


async def _llm_health_loop():
    from app.llm.factory import get_provider
    while True:
        await get_provider().health()
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.analyze import analyze_page
    from app.quiz import ensure_questions
    from app.quiz_jobs import QuizPreparation
    from app.adapt_jobs import AdaptPreparation
    init_db()
    seed_demo()
    with get_db() as conn:
        demo_pages = conn.execute("SELECT p.doc_id,p.page_no FROM pages p JOIN documents d ON d.id=p.doc_id WHERE d.is_demo=1").fetchall()
    for row in demo_pages:
        await run_in_threadpool(analyze_page, row["doc_id"], row["page_no"])
        await ensure_questions(row["doc_id"], row["page_no"])
    from app.llm.factory import effective_provider
    if settings.embeddings_enabled and effective_provider() != "mock":
        from app.adapt import embedding_vectors
        if await run_in_threadpool(embedding_vectors, ["Китап"]) is None:
            logger.warning("Local semantic model unavailable; rewrites will retain the original text")
    health_task = asyncio.create_task(_llm_health_loop(), name="llm-health")
    app.state.quiz_jobs = QuizPreparation()
    app.state.adapt_jobs = AdaptPreparation()
    app.state.llm_health_task = health_task
    try:
        yield
    finally:
        await app.state.quiz_jobs.close()
        await app.state.adapt_jobs.close()
        health_task.cancel()
        with suppress(asyncio.CancelledError):
            await health_task
        from app.llm.factory import close_provider
        await close_provider()


class RequestSizeLimitMiddleware:
    """Bound actual received bytes, including chunked bodies, before form parsing."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        is_upload = scope.get("path") == "/api/documents"
        limit = (settings.max_upload_mb + 1) * 1024 * 1024 if is_upload else 256 * 1024
        headers = dict(scope.get("headers", []))
        length = headers.get(b"content-length")
        if length and (not length.isdigit() or int(length) > limit):
            return await self._reject(scope, receive, send, is_upload)
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > limit:
                return await self._reject(scope, receive, send, is_upload)
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        sent = False
        async def buffered_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()
        await self.app(scope, buffered_receive, send)

    async def _reject(self, scope, receive, send, is_upload):
        detail = (f"Размер загрузки не должен превышать {settings.max_upload_mb} МБ."
                  if is_upload else "Слишком большой запрос. Сократите текст и повторите действие.")
        await JSONResponse({"detail": detail}, 413)(scope, receive, send)


app = FastAPI(title="KITAPBU · Адаптив уку", version="1.0.0", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="kitapbu_session",
                   same_site="lax", https_only=settings.cookie_secure, max_age=60 * 60 * 24 * 30)
app.add_middleware(RequestSizeLimitMiddleware)
app.mount("/static", StaticFiles(directory=str(ROOT / "app/static")), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "DENY"
    # Статика кэшируется, но браузер каждый раз сверяет ETag: иначе после
    # правки стилей или скриптов страница час показывает старую версию.
    response.headers["Cache-Control"] = "no-store" if not request.url.path.startswith("/static/") else "public, no-cache"
    return response


def render(request: Request, name: str, status_code: int = 200, **context):
    from app.llm.factory import provider_status
    common = dict(user=auth.current_user(request), csrf_token=auth.csrf_token(request),
                  provider_status=provider_status())
    common.update(context)
    return templates.TemplateResponse(request=request, name=name, context=common, status_code=status_code)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if exc.status_code == 404 and detail == "Not Found":
        detail = "Эта страница не найдена. Вернитесь в библиотеку."
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": detail}, status_code=exc.status_code)
    return render(request, "error.html", exc.status_code, error=detail, message=detail, status_code_value=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    return JSONResponse({"detail": "Проверьте введённые данные и повторите действие."}, 422)


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    logger.exception("Request failed: %s", request.url.path)
    detail = "Не удалось выполнить действие. Попробуйте ещё раз или вернитесь в библиотеку."
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": detail}, 500)
    return render(request, "error.html", 500, error=detail, message=detail, status_code_value=500)


def accessible_document(doc_id: int, user: dict | None) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row or (not row["is_demo"] and (not user or row["owner_id"] != user["id"])):
        raise HTTPException(404, "Текст не найден или недоступен.")
    if row["content_rating"] == "mature" and not is_adult((user or {}).get("birth_year")):
        raise HTTPException(404, "Этот текст доступен только читателям старше 18 лет.")
    return dict(row)


def get_session(user_id: int, doc_id: int, *, isolated: bool | None = None, restart: bool = False) -> dict:
    with get_db() as conn:
        current = conn.execute("SELECT * FROM reading_sessions WHERE user_id=? AND doc_id=?", (user_id,doc_id)).fetchone()
        if current and not restart and (isolated is None or bool(current["isolated"]) == isolated):
            return dict(current)
        # Only session creation/reset needs SQLite's single writer lock. Recheck
        # after acquiring it because another request may have created the session.
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM reading_sessions WHERE user_id=? AND doc_id=?", (user_id,doc_id)).fetchone()
        if current and not restart and (isolated is None or bool(current["isolated"]) == isolated):
            return dict(current)
        # Implicit resume retains the current mode; an explicit mode change starts a new session.
        chosen_isolation = bool(current["isolated"]) if current and isolated is None else bool(isolated)
        if current:
            conn.execute("DELETE FROM reading_sessions WHERE id=?", (current["id"],))
            conn.execute("DELETE FROM adaptations WHERE user_id=? AND doc_id=?", (user_id,doc_id))
        conn.execute("INSERT OR IGNORE INTO user_state(user_id) VALUES(?)", (user_id,))
        state = conn.execute("SELECT * FROM user_state WHERE user_id=?", (user_id,)).fetchone()
        fields = ["level","rate_concrete","rate_gist","rate_grammar","attempts_concrete","attempts_gist","attempts_grammar"]
        values = [2.0,.5,.5,.5,0,0,0] if chosen_isolation else [state[key] for key in fields]
        cursor = conn.execute("""INSERT INTO reading_sessions(user_id,doc_id,isolated,level,
            rate_concrete,rate_gist,rate_grammar,attempts_concrete,attempts_gist,attempts_grammar,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (user_id,doc_id,int(chosen_isolation),*values,int(time.time())))
        return dict(conn.execute("SELECT * FROM reading_sessions WHERE id=?", (cursor.lastrowid,)).fetchone())


# Pressing «Упростить страницу» again on one page is re-reading, not struggling: it counts once.
ONCE_PER_PAGE_ACTIONS = {"page_simplify"}


def with_page_help(state: dict, page_no: int, record: str | None = None) -> dict:
    """Count help requests on this page; the threshold lowers the page's hints and nudges the vocabulary rate once."""
    from app.scoring import HELP_THRESHOLD, register_struggle
    with get_db() as conn:
        if record:
            # The once-per-page check and the threshold crossing belong to the
            # same transaction, including simultaneous tabs of one reader.
            conn.execute("BEGIN IMMEDIATE")
        if record in ONCE_PER_PAGE_ACTIONS and conn.execute(
                "SELECT 1 FROM help_events WHERE session_id=? AND page_no=? AND action=? LIMIT 1",
                (state["id"],page_no,record)).fetchone():
            record = None
        if record:
            conn.execute("INSERT INTO help_events(session_id,page_no,action,ts) VALUES(?,?,?,?)",
                         (state["id"],page_no,record,int(time.time())))
        count = conn.execute("SELECT COUNT(*) FROM help_events WHERE session_id=? AND page_no=?", (state["id"],page_no)).fetchone()[0]
        crossed = bool(record) and count == HELP_THRESHOLD
        if crossed:
            register_struggle(conn,state["id"])
            state = dict(conn.execute("SELECT * FROM reading_sessions WHERE id=?", (state["id"],)).fetchone())
    return {**state,"page_help":count,"hints_lowered":crossed}


async def page_data(doc_id: int, page_no: int, user: dict, quiz_jobs=None, adapt_jobs=None) -> dict:
    from app.analyze import analyze_page
    from app.scoring import knobs
    document = accessible_document(doc_id,user)
    if not 1 <= page_no <= document["page_count"]:
        raise HTTPException(404,"В тексте нет такой страницы.")
    state = with_page_help(get_session(user["id"],doc_id),page_no)
    analysis = await run_in_threadpool(analyze_page,doc_id,page_no)
    with get_db() as conn:
        conn.execute("UPDATE reading_sessions SET last_page=? WHERE id=?", (page_no,state["id"]))
        total = conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE doc_id=? AND page_no=? AND language='ru'", (doc_id,page_no)).fetchone()[0]
        answered = conn.execute("""SELECT COUNT(*) FROM quiz_answers a JOIN quiz_questions q ON q.id=a.question_id
            WHERE a.session_id=? AND q.doc_id=? AND q.page_no=? AND q.language='ru'""", (state["id"],doc_id,page_no)).fetchone()[0]
    # Deliver the text immediately; the browser requests adaptation independently.
    adaptation = None
    quiz_status = quiz_jobs.visit(user["id"], doc_id, page_no, document["page_count"]) if quiz_jobs is not None else "unavailable"
    if adapt_jobs is not None:
        adapt_jobs.visit(user["id"], doc_id, page_no, document["page_count"])
    return dict(document=document,page_no=page_no,page_count=document["page_count"],analysis=analysis,
                state=state,knobs=knobs(state),adaptation=adaptation,quiz_status=quiz_status,
                quiz_completed=total > 0 and answered >= total and quiz_status not in {"preparing", "deferred"})


def _demo_order(preferred: list[str]) -> tuple[str, list[str]]:
    """Preferred genres first, then the stable id order; nothing is hidden by preference."""
    if not preferred:
        return "id", []
    return f"CASE WHEN genre IN ({','.join('?' * len(preferred))}) THEN 0 ELSE 1 END,id", preferred


@app.get("/", response_class=HTMLResponse)
def library(request: Request, page: int = 1, genre: str | None = None):
    user = auth.current_user(request)
    genre = genre if genre in GENRES else None
    condition, params = "1=1", []
    if genre:
        condition, params = "genre=?", [genre]
    if not is_adult(user.get("birth_year") if user else None):
        condition += " AND content_rating != 'mature'"
    order, order_params = _demo_order(split_genres(user["genres"]) if user and not genre else [])
    page_size = 8
    with get_db() as conn:
        demos = conn.execute(f"SELECT * FROM documents WHERE is_demo=1 AND {condition} ORDER BY {order}",
                             [*params, *order_params]).fetchall()
        owner = user["id"] if user else -1
        total = conn.execute(f"SELECT COUNT(*) FROM documents WHERE is_demo=0 AND owner_id=? AND {condition}", [owner,*params]).fetchone()[0]
        pages = max(1, math.ceil(total / page_size))
        page = max(1, min(page, pages))
        uploads = conn.execute(f"""SELECT * FROM documents WHERE is_demo=0 AND owner_id=? AND {condition}
            ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?""", [owner,*params,page_size,(page-1)*page_size]).fetchall()
    return render(request,"library.html",docs=[dict(r) for r in [*demos,*uploads]],
                  page=page,pages=pages,total=total,page_size=page_size,genre=genre,genres=GENRES,ocr_provider=settings.ocr_provider)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request,"auth.html",mode="login",error=None)


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    return render(request,"auth.html",mode="register",error=None,current_year=time.gmtime().tm_year)


@app.post("/auth/{action}")
async def authenticate(request: Request, action: str):
    if action not in {"login","register","logout"}:
        raise HTTPException(404)
    form = await request.form()
    auth.check_csrf(request,str(form.get("csrf_token","")))
    if action == "logout":
        request.session.clear()
        return RedirectResponse("/",303)
    try:
        if action == "register":
            user = await run_in_threadpool(auth.register,request,str(form.get("login","")),str(form.get("password","")),
                level=str(form.get("level","")),
                placement_mode=str(form.get("placement_mode","test")),birth_year=str(form.get("birth_year","")))
        else:
            user = await run_in_threadpool(auth.login_user,request,str(form.get("login","")),str(form.get("password","")))
    except ValueError as exc:
        return render(request,"auth.html",400,mode=action,error=str(exc),current_year=time.gmtime().tm_year)
    return RedirectResponse("/placement" if action == "register" and not user["placement_completed"] else "/",303)


@app.get("/read/{doc_id}", response_class=HTMLResponse)
async def reader(request: Request, doc_id: int, page: int | None = None):
    user = auth.ensure_user(request)
    accessible_document(doc_id,user)
    state = get_session(user["id"],doc_id)
    selected_page = page if page is not None else state["last_page"]
    payload = await page_data(doc_id,selected_page,user,request.app.state.quiz_jobs,request.app.state.adapt_jobs)
    return render(request,"reader.html",document=payload["document"],page_no=selected_page,initial_data=payload)


class SessionInput(BaseModel):
    doc_id: int = Field(gt=0)
    isolated: bool | None = None
    restart: bool = False


@app.post("/api/sessions")
def start_session(request: Request, data: SessionInput):
    auth.check_csrf(request)
    user = auth.ensure_user(request)
    accessible_document(data.doc_id,user)
    return get_session(user["id"],data.doc_id,isolated=data.isolated,restart=data.restart)


@app.get("/api/pages/{doc_id}/{page_no}")
async def get_page(request: Request, doc_id: int, page_no: int):
    return await page_data(doc_id,page_no,auth.ensure_user(request),request.app.state.quiz_jobs,request.app.state.adapt_jobs)


def _save_uploaded_document(user_id, title, source_type, pages, genre, deadline):
    """Keep database lock waits off the event loop and never commit an expired upload."""
    if time.monotonic() >= deadline:
        raise TimeoutError(UPLOAD_TIMEOUT_MESSAGE)
    with get_db() as conn:
        now = int(time.time())
        cursor = conn.execute("""INSERT INTO documents(owner_id,title,source_type,page_count,created_at,genre)
            VALUES(?,?,?,?,?,?)""", (user_id,title or "Мой текст",source_type,len(pages),now,genre))
        doc_id = cursor.lastrowid
        conn.executemany("INSERT INTO pages VALUES(?,?,?)", [(doc_id,n,text) for n,text in enumerate(pages,1)])
        conn.execute("INSERT OR IGNORE INTO user_state(user_id) VALUES(?)", (user_id,))
        conn.execute("""INSERT INTO reading_sessions(user_id,doc_id,isolated,level,
            rate_concrete,rate_gist,rate_grammar,attempts_concrete,attempts_gist,attempts_grammar,created_at)
            SELECT user_id,?,0,level,rate_concrete,rate_gist,rate_grammar,
                attempts_concrete,attempts_gist,attempts_grammar,? FROM user_state WHERE user_id=?""",
            (doc_id,now,user_id))
        if time.monotonic() >= deadline:
            raise TimeoutError(UPLOAD_TIMEOUT_MESSAGE)
    return {"doc_id":doc_id,"page_count":len(pages)}


@app.post("/api/documents")
async def upload_document(request: Request):
    from app.ingest import MAX_BOOK_PAGES, MAX_TEXT_CHARS, extract_pages
    auth.check_csrf(request)
    user = auth.ensure_user(request)
    form = await request.form(max_files=30,max_fields=8,max_part_size=settings.max_upload_mb * 1024 * 1024)
    files = form.getlist("files")
    title = str(form.get("title","")).strip()[:160]
    genre = str(form.get("genre",DEFAULT_GENRE))
    if genre not in GENRES:
        genre = DEFAULT_GENRE
    ocr_provider = str(form.get("ocr_provider",settings.ocr_provider))
    if ocr_provider not in {"yandex", "tesseract"}:
        await form.close()
        raise HTTPException(422,"Выберите способ распознавания текста.")
    pasted = str(form.get("text","")).strip()
    pages, source_type, size = [], "text", len(pasted.encode())
    text_size = 0
    deadline = time.monotonic() + UPLOAD_PROCESSING_TIMEOUT
    try:
        async with asyncio.timeout(UPLOAD_PROCESSING_TIMEOUT):
            if size > settings.max_upload_mb * 1024 * 1024:
                raise HTTPException(413,f"Общий размер текста и файлов не должен превышать {settings.max_upload_mb} МБ.")
            if pasted:
                pages.extend(await run_in_threadpool(extract_pages,"text.txt",pasted.encode(),deadline=deadline))
                text_size += sum(map(len,pages))
            for file in files:
                if await request.is_disconnected():
                    raise HTTPException(499,"Загрузка отменена: соединение с приложением закрыто.")
                if not hasattr(file,"read") or not file.filename:
                    continue
                content = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
                await file.close()
                size += len(content)
                if size > settings.max_upload_mb * 1024 * 1024:
                    raise HTTPException(413,f"Общий размер файлов не должен превышать {settings.max_upload_mb} МБ.")
                extracted = await run_in_threadpool(extract_pages,file.filename,content,ocr_provider,deadline=deadline)
                text_size += sum(map(len,extracted))
                if text_size > MAX_TEXT_CHARS:
                    raise HTTPException(422,"Слишком много текста. Максимум — 300 000 символов на документ.")
                pages.extend(extracted)
                if len(pages) > MAX_BOOK_PAGES:
                    raise HTTPException(422,f"За один раз можно загрузить до {MAX_BOOK_PAGES} страниц.")
                title = title or Path(file.filename).stem[:160]
                suffix = Path(file.filename).suffix.lower()
                source_type = "pdf" if suffix == ".pdf" else ("text" if suffix == ".txt" else "image")
            if not pages:
                raise HTTPException(422,"Выберите файл или вставьте текст.")
            if len(pages) > MAX_BOOK_PAGES:
                raise HTTPException(422,f"За один раз можно загрузить до {MAX_BOOK_PAGES} страниц.")
            if await request.is_disconnected():
                raise HTTPException(499,"Загрузка отменена: соединение с приложением закрыто.")
            return await run_in_threadpool(_save_uploaded_document,user["id"],title,source_type,pages,genre,deadline)
    except TimeoutError as exc:
        raise HTTPException(504,UPLOAD_TIMEOUT_MESSAGE) from exc
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc
    finally:
        await form.close()


@app.delete("/api/documents/{doc_id}")
def delete_document(request: Request, doc_id: int):
    auth.check_csrf(request)
    user = auth.ensure_user(request)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT owner_id,is_demo FROM documents WHERE id=?", (doc_id,)).fetchone()
        if not row or row["is_demo"] or row["owner_id"] != user["id"]:
            raise HTTPException(404,"Загруженный текст не найден.")
        # These historical cache tables predate foreign keys; remove them explicitly.
        conn.execute("DELETE FROM quiz_questions WHERE doc_id=?", (doc_id,))
        conn.execute("DELETE FROM adaptations WHERE doc_id=?", (doc_id,))
        conn.execute("DELETE FROM page_analysis WHERE doc_id=?", (doc_id,))
        conn.execute("DELETE FROM documents WHERE id=?", (doc_id,))
    request.app.state.quiz_jobs.forget_document(doc_id)
    request.app.state.adapt_jobs.forget_document(doc_id)
    return {"deleted":True,"doc_id":doc_id}


class SelectionRange(BaseModel):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    text: str = Field(min_length=1,max_length=10000)


class SelectionInput(BaseModel):
    doc_id: int = Field(gt=0)
    page_no: int = Field(gt=0)
    action: Literal["translate","simplify","morph","comment"]
    selection: SelectionRange
    sentence: str = Field(min_length=1,max_length=20000)
    paragraph: str = Field(min_length=1,max_length=30000)
    comment: str = Field(default="",max_length=1500)
    adaptation_id: int | None = Field(default=None,gt=0)


@app.post("/api/selection")
async def selection_action(request: Request, data: SelectionInput):
    from app.analyze import PARAGRAPH_RE, SENTENCE_RE
    from app.adapt import adapt_text
    from app.morph import explain
    from app.translate import selection_translation
    auth.check_csrf(request)
    user = auth.ensure_user(request)
    accessible_document(data.doc_id,user)
    with get_db() as conn:
        row = conn.execute("SELECT raw_text FROM pages WHERE doc_id=? AND page_no=?", (data.doc_id,data.page_no)).fetchone()
    if not row:
        raise HTTPException(404,"Страница не найдена.")
    text = row["raw_text"]
    if data.adaptation_id is not None:
        # The client identifies a saved, validated rewrite; it never supplies
        # authoritative text. Public demo rewrites may be shared by readers.
        with get_db() as conn:
            saved = conn.execute(
                "SELECT result FROM adaptations WHERE id=? AND doc_id=? AND page_no=? "
                "AND scope='page' AND validated=1",
                (data.adaptation_id,data.doc_id,data.page_no),
            ).fetchone()
        if not saved:
            raise HTTPException(422,"Упрощённый текст изменился. Откройте страницу заново.")
        adaptation = json.loads(saved["result"])
        if adaptation.get("original") != text or not isinstance(adaptation.get("text"),str):
            raise HTTPException(422,"Упрощённый текст изменился. Откройте страницу заново.")
        text = adaptation["text"]
    start,end = data.selection.start,data.selection.end
    if not start < end <= len(text) or text[start:end] != data.selection.text:
        raise HTTPException(422,"Выделение изменилось. Выделите фрагмент ещё раз.")
    match = next((m for m in PARAGRAPH_RE.finditer(text)
                  if m.start() <= start and m.start() + len(m.group().rstrip()) >= end),None)
    if match is None:
        raise HTTPException(422,"Выделите текст внутри одного абзаца.")
    paragraph = {"text":match.group().rstrip(),"start":match.start()}
    sentences = [s.group().strip() for s in SENTENCE_RE.finditer(paragraph["text"])
                 if s.end()+match.start() > start and s.start()+match.start() < end]
    sentence = " ".join(sentences) or paragraph["text"]
    # Context is derived from stored boundaries, never trusted to user input.
    state = with_page_help(get_session(user["id"],data.doc_id),data.page_no,record=data.action)
    progress = {"page_help":state["page_help"],"hints_lowered":state["hints_lowered"]}
    if data.action == "translate":
        return {**await selection_translation(data.selection.text,sentence),**progress}
    if data.action == "morph":
        return {**await run_in_threadpool(explain,data.selection.text),**progress}
    result = await adapt_text(data.selection.text,state,comment=data.comment,context=paragraph["text"],
                              selection=True,context_start=start-paragraph["start"])
    result.update(progress)
    import hashlib
    fingerprint = hashlib.sha256(json.dumps({"knobs":result.get("knobs"),"text":data.selection.text,
        "context":paragraph["text"],"comment":data.comment},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    with get_db() as conn:
        conn.execute("""INSERT INTO adaptations(doc_id,page_no,user_id,scope,knobs_hash,comment,result,
            validated,fail_stage,created_at) VALUES(?,?,?,'selection',?,?,?,?,?,?)""",
            (data.doc_id,data.page_no,user["id"],fingerprint,data.comment,json.dumps(result,ensure_ascii=False),
             int(result.get("validated",False)),result.get("fail_stage"),int(time.time())))
    return result


@app.post("/api/pages/{doc_id}/{page_no}/adapt")
async def simplify_page(request: Request, doc_id: int, page_no: int):
    from app.adapt import adapt_page
    auth.check_csrf(request)
    user = auth.ensure_user(request)
    document = accessible_document(doc_id,user)
    if not 1 <= page_no <= document["page_count"]:
        raise HTTPException(404,"Страница не найдена.")
    return await adapt_page(doc_id,page_no,user["id"],
                            with_page_help(get_session(user["id"],doc_id),page_no,record="page_simplify"))


@app.get("/api/quiz/{doc_id}/{page_no}")
async def get_quiz(request: Request, doc_id: int, page_no: int):
    from app.quiz import load_questions, public_questions
    user = auth.ensure_user(request)
    document = accessible_document(doc_id,user)
    if not 1 <= page_no <= document["page_count"]:
        raise HTTPException(404,"Страница не найдена.")
    preparation = request.app.state.quiz_jobs.schedule(doc_id,page_no)
    questions = load_questions(doc_id,page_no)
    return {"questions":public_questions(questions),"status":preparation}


@app.post("/api/pages/{doc_id}/{page_no}/adapt/stream")
async def stream_adaptation(request: Request, doc_id: int, page_no: int):
    from app.adapt import adapt_page
    auth.check_csrf(request)
    user = auth.ensure_user(request)
    document = accessible_document(doc_id,user)
    if not 1 <= page_no <= document["page_count"]:
        raise HTTPException(404,"Страница не найдена.")
    state = with_page_help(get_session(user["id"],doc_id),page_no,record="page_simplify")

    async def events():
        queue = asyncio.Queue()
        async def work():
            try:
                result = await adapt_page(doc_id,page_no,user["id"],state,on_progress=queue.put)
                await queue.put({"type":"result","result":result})
            except Exception:
                logger.exception("Streaming adaptation failed")
                await queue.put({"type":"error","detail":"Не удалось подобрать подсказки. Попробуйте ещё раз."})
        task = asyncio.create_task(work())
        try:
            yield json.dumps({"type":"progress","paragraph":0,"total":0}) + "\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(),timeout=5)
                except TimeoutError:
                    event = {"type":"heartbeat"}
                yield json.dumps(event,ensure_ascii=False) + "\n"
                if event["type"] in {"result","error"}:
                    break
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    return StreamingResponse(events(),media_type="application/x-ndjson",headers={"X-Accel-Buffering":"no"})


class AnswerInput(BaseModel):
    question_id: int = Field(gt=0)
    chosen_id: str = Field(min_length=1,max_length=64)


@app.post("/api/quiz/answer")
def answer_quiz(request: Request, data: AnswerInput):
    from app.scoring import update_answer, knobs
    auth.check_csrf(request)
    user = auth.ensure_user(request)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM quiz_questions WHERE id=?", (data.question_id,)).fetchone()
    if not row:
        raise HTTPException(404,"Вопрос не найден.")
    question = dict(row)
    accessible_document(question["doc_id"],user)
    if data.chosen_id not in {o["id"] for o in json.loads(question["options"])}:
        raise HTTPException(422,"Выберите один из предложенных ответов.")
    session = get_session(user["id"],question["doc_id"])
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute("SELECT * FROM quiz_answers WHERE session_id=? AND question_id=?", (session["id"],question["id"])).fetchone()
        if previous:
            correct = bool(previous["is_correct"])
            chosen = previous["chosen_id"]
            state = dict(conn.execute("SELECT * FROM reading_sessions WHERE id=?", (session["id"],)).fetchone())
        else:
            correct = data.chosen_id == question["correct_id"]
            chosen = data.chosen_id
            conn.execute("""INSERT INTO quiz_answers(question_id,user_id,session_id,chosen_id,is_correct,ts)
                VALUES(?,?,?,?,?,?)""", (question["id"],user["id"],session["id"],chosen,int(correct),int(time.time())))
            state = update_answer(conn,session["id"],question["axis"],correct)
    return dict(correct=correct,correct_id=question["correct_id"],chosen_id=chosen,
                explanation=question["explanation"],state=state,knobs=knobs(state),already_answered=bool(previous))


@app.get("/api/status")
async def status():
    from app.llm.factory import get_provider, provider_status
    from app.morph import status as morph_status
    from app.ingest import status as ingest_status
    await get_provider().health()
    morphology, ingest = await asyncio.gather(run_in_threadpool(morph_status),run_in_threadpool(ingest_status))
    jobs = app.state.quiz_jobs
    return {**provider_status(),"morphology":morphology,"ingest":ingest,
            "quiz_preparation":{"queued":len(jobs.queue),"running":len(jobs.pending)-len(jobs.queue),"lookahead":2}}


@app.get("/health")
def health():
    with get_db() as conn:
        conn.execute("SELECT 1")
    return {"status":"ok","app":"KITAPBU"}


from app.account_routes import router as account_router
app.include_router(account_router)
