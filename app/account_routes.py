"""Profile, a short placement screen, and administration behind an explicit role."""
import math
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from app import auth
from app.account_schema import AUDIENCES, LEVELS, apply_level, parse_audience, parse_level
from app.db import get_db

router = APIRouter()

# Original screening questions. This short exercise is an orientation, not a
# calibrated CEFR exam; C2 can only be selected manually.
PLACEMENT = (
    ("a1_1", "Как переводится «китап»?", ("Книга", "Дом", "Вода", "Дорога"), 0),
    ("a1_2", "Что означает «Мин өйдә»?", ("Я иду домой", "Я дома", "Это мой дом", "Дома никого нет"), 1),
    ("a2_1", "«Балалар бакчада уйныйлар». Где играют дети?", ("В школе", "На улице", "В саду", "В комнате"), 2),
    ("a2_2", "«Кичә без китапханәгә бардык». Когда произошло действие?", ("Завтра", "Сейчас", "Каждый день", "Вчера"), 3),
    ("b1_1", "«Яңгыр яуса да, без юлга чыктык». Что произошло?", ("Поездку отменили из-за дождя", "В путь вышли, несмотря на дождь", "В путь вышли до дождя", "Дождь начался после поездки"), 1),
    ("b1_2", "«Ул миңа шалтыратырга вәгъдә итте, ләкин шалтыратмады». Что не было выполнено?", ("Просьба прийти", "Обещание написать", "Обещание позвонить", "Просьба подождать"), 2),
    ("b2_1", "«Вакытында килгән булсаң, очрашуга өлгергән булыр идең». Какой смысл передаёт фраза?", ("Совет о будущей встрече", "Уверенность в своевременном приходе", "Просьбу перенести встречу", "Нереализованную возможность в прошлом"), 3),
    ("b2_2", "«Тәкъдим кызыклы булуына карамастан, аны кабул итмәделәр». Как связаны части предложения?", ("Уступка: интересное предложение всё же отклонили", "Причина: предложение отклонили из-за его интересности", "Цель: предложение отклонили, чтобы его улучшить", "Условие: предложение примут, если оно интересно"), 0),
    ("c1_1", "«Бу карарның нәтиҗәләре бүген үк күренмәсә дә, киләчәктә аларның әһәмияте ачыкланачак». Что утверждает автор?", ("Решение не имеет последствий", "Значимость последствий станет ясна позднее", "Последствия уже полностью ясны", "Будущее значение решения отрицается"), 1),
    ("c1_2", "«Аның сүзләрен туры мәгънәдә аңлау дөрес булмас иде: биредә яшерен киная бар». Как следует понимать высказывание?", ("Только буквально", "Как подробную инструкцию", "С учётом скрытого намёка", "Как сообщение без подтекста"), 2),
)


def render(request, name, status_code=200, **context):
    # Shared templates/status without importing main while its routes load.
    from app.main import render as main_render
    return main_render(request, name, status_code, **context)


def require_admin(request):
    user = auth.current_user(request)
    if not user or user["is_guest"] or not user["is_admin"]:
        raise HTTPException(403, "Этот раздел доступен администратору.")
    return user


def audit(conn, actor_id, action, subject):
    conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(?,?,?,?)",
                 (actor_id, action, str(subject), int(time.time())))


@router.get("/profile")
def profile(request: Request):
    user = auth.ensure_user(request)
    with get_db() as conn:
        state = dict(conn.execute("SELECT * FROM user_state WHERE user_id=?", (user["id"],)).fetchone())
        sessions = [dict(row) for row in conn.execute("""SELECT s.*,d.title,d.page_count FROM reading_sessions s
            JOIN documents d ON d.id=s.doc_id WHERE s.user_id=? ORDER BY s.created_at DESC LIMIT 50""", (user["id"],))]
    notice = {"level": "Уровень обновлён. Он учтён и в уже начатых историях.",
              "audience": "Читательская группа сохранена.",
              "placement": "Ориентировочный уровень сохранён. Его можно уточнить вручную.",
              "reset": "Общий уровень и показатели сброшены. Отдельные сеансы сохранены."}.get(request.query_params.get("saved", ""))
    return render(request, "profile.html", user=user, state=state, sessions=sessions,
                  levels=LEVELS, audiences=AUDIENCES, notice=notice)


@router.post("/profile/level")
async def set_level(request: Request):
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    user = auth.ensure_user(request)
    try:
        level = parse_level(form.get("level"))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with get_db() as conn:
        apply_level(conn, user["id"], level)
    return RedirectResponse("/profile?saved=level", 303)


@router.post("/profile/reset")
async def reset_progress(request: Request):
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    user = auth.ensure_user(request)
    with get_db() as conn:
        apply_level(conn, user["id"], 2, event="reset_global", reset=True)
    return RedirectResponse("/profile?saved=reset", 303)


@router.post("/profile/audience")
async def set_audience(request: Request):
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    user = auth.ensure_user(request)
    try:
        audience = parse_audience(form.get("audience"))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with get_db() as conn:
        conn.execute("UPDATE users SET audience=? WHERE id=?", (audience, user["id"]))
    return RedirectResponse("/profile?saved=audience", 303)


@router.get("/placement")
def placement_page(request: Request):
    user = auth.ensure_user(request)
    questions = [{"id": q[0], "prompt": q[1], "options": q[2]} for q in PLACEMENT]
    return render(request, "placement.html", user=user, questions=questions)


@router.post("/placement")
async def placement_submit(request: Request):
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    user = auth.ensure_user(request)
    answers = []
    for key, _, _, correct in PLACEMENT:
        answer = str(form.get(key, ""))
        if answer not in {"0", "1", "2", "3", "unknown"}:
            raise HTTPException(422, "Ответьте на каждый вопрос. Если не знаете ответ, выберите «Не знаю».")
        answers.append(answer == str(correct))
    level = 1
    for group in range(5):
        if not all(answers[group * 2:group * 2 + 2]):
            break
        level = max(1, group + 1)
    with get_db() as conn:
        apply_level(conn, user["id"], level, event="placement_screening")
    return RedirectResponse("/profile?saved=placement", 303)


@router.get("/admin")
def admin_page(request: Request, page: int = 1, q: str = ""):
    user = require_admin(request)
    q = q.strip()[:80]
    page = max(1, page)
    with get_db() as conn:
        counts = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in ("users", "documents", "lexicon", "simple_words")}
        pages = max(1, math.ceil(counts["documents"] / 30))
        page = min(page, pages)
        documents = [dict(row) for row in conn.execute("""SELECT d.*,u.login AS owner_login FROM documents d
            LEFT JOIN users u ON u.id=d.owner_id ORDER BY d.created_at DESC,d.id DESC LIMIT 30 OFFSET ?""", ((page - 1) * 30,))]
        users = [dict(row) for row in conn.execute("""SELECT u.id,u.login,u.is_admin,u.audience,u.placement_completed,s.level
            FROM users u LEFT JOIN user_state s ON s.user_id=u.id WHERE u.is_guest=0 ORDER BY u.id DESC LIMIT 100""")]
        lexicon = [dict(row) for row in conn.execute("""SELECT l.*,s.lemma AS simple_lemma FROM lexicon l
            LEFT JOIN simple_words s ON s.id=l.simple_word_id
            WHERE l.lemma LIKE ? OR l.translation_ru LIKE ? ORDER BY l.lemma,l.pos LIMIT 30""", (f"%{q}%", f"%{q}%"))] if q else []
        simple_words = [dict(row) for row in conn.execute("""SELECT id,lemma,pos,level,translation_ru FROM simple_words
            WHERE lemma LIKE ? OR translation_ru LIKE ? ORDER BY lemma,pos LIMIT 50""", (f"%{q}%", f"%{q}%"))] if q else []
        events = [dict(row) for row in conn.execute("""SELECT a.*,u.login FROM admin_events a LEFT JOIN users u ON u.id=a.actor_id
            ORDER BY a.id DESC LIMIT 20""")]
    return render(request, "admin.html", user=user, counts=counts, documents=documents, users=users,
                  lexicon=lexicon, simple_words=simple_words, events=events, page=page, pages=pages, q=q,
                  levels=LEVELS, audiences={**AUDIENCES, "all": "Для всех"}, saved=request.query_params.get("saved") == "1")


@router.post("/admin/documents/{doc_id}/moderation")
async def moderate_document(request: Request, doc_id: int):
    user = require_admin(request)
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    audience, rating = form.get("audience"), form.get("content_rating")
    if audience not in {*AUDIENCES, "all"} or rating not in {"unreviewed", "safe", "mature"}:
        raise HTTPException(422, "Проверьте читательскую группу и возрастную отметку.")
    if audience == "children" and rating == "mature":
        raise HTTPException(422, "Текст для взрослых нельзя отнести к детской группе.")
    with get_db() as conn:
        if not conn.execute("SELECT id FROM documents WHERE id=?", (doc_id,)).fetchone():
            raise HTTPException(404, "Текст не найден.")
        conn.execute("UPDATE documents SET audience=?,content_rating=? WHERE id=?", (audience, rating, doc_id))
        audit(conn, user["id"], "document_moderation", f"{doc_id}: {audience}/{rating}")
    return RedirectResponse("/admin?saved=1", 303)


@router.get("/admin/documents/{doc_id}")
def preview_document(request: Request, doc_id: int, page: int = 1):
    user = require_admin(request)
    with get_db() as conn:
        document = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        if not document or not 1 <= page <= document["page_count"]:
            raise HTTPException(404, "Текст или страница не найдены.")
        content = conn.execute("SELECT raw_text FROM pages WHERE doc_id=? AND page_no=?", (doc_id, page)).fetchone()
        if not content:
            raise HTTPException(404, "Страница не найдена.")
    return render(request, "admin_document.html", user=user, document=dict(document), page=page, text=content[0])


@router.post("/admin/users/{user_id}/role")
async def set_admin_role(request: Request, user_id: int):
    user = require_admin(request)
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    value = str(form.get("is_admin", ""))
    if value not in {"0", "1"}:
        raise HTTPException(422, "Некорректная роль.")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        target = conn.execute("SELECT is_guest,is_admin FROM users WHERE id=?", (user_id,)).fetchone()
        if not target or target["is_guest"]:
            raise HTTPException(404, "Зарегистрированный пользователь не найден.")
        if value == "0" and target["is_admin"] and conn.execute("SELECT COUNT(*) FROM users WHERE is_admin=1 AND is_guest=0").fetchone()[0] <= 1:
            raise HTTPException(409, "Сначала назначьте другого администратора.")
        conn.execute("UPDATE users SET is_admin=? WHERE id=?", (int(value), user_id))
        audit(conn, user["id"], "admin_role", f"{user_id}: {value}")
    return RedirectResponse("/admin?saved=1", 303)


@router.post("/admin/lexicon")
async def edit_lexicon(request: Request):
    user = require_admin(request)
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    lemma, pos = str(form.get("lemma", "")), str(form.get("pos", ""))
    try:
        level = parse_level(form.get("level"))
        simple_id = int(form["simple_word_id"]) if str(form.get("simple_word_id", "")).strip() else None
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "Укажите уровень A1–C2 и числовой ID простого слова либо оставьте ID пустым.") from exc
    status = str(form.get("mapping_status", "none"))
    relation = str(form.get("mapping_relation", "synonym"))
    if status not in {"none", "candidate", "approved"} or relation not in {"synonym", "broader"}:
        raise HTTPException(422, "Некорректная связь слов.")
    if simple_id is None:
        status = "none"
    elif status == "none":
        raise HTTPException(422, "Для выбранной замены укажите «Кандидат» или «Проверена».")
    with get_db() as conn:
        if not conn.execute("SELECT lemma FROM lexicon WHERE lemma=? AND pos=?", (lemma, pos)).fetchone():
            raise HTTPException(404, "Лемма не найдена.")
        if simple_id is not None:
            target = conn.execute("SELECT lemma,pos,level FROM simple_words WHERE id=?", (simple_id,)).fetchone()
            if not target or target["pos"] != pos or target["level"] >= level or target["lemma"] == lemma:
                raise HTTPException(422, "Выберите более простое слово той же части речи.")
        conn.execute("""UPDATE lexicon SET level=?,level_source='manual',level_reviewed=1,simple_word_id=?,
            mapping_status=?,mapping_relation=?,updated_at=? WHERE lemma=? AND pos=?""",
                     (level, simple_id, status, relation, int(time.time()), lemma, pos))
        audit(conn, user["id"], "lexicon_edit", f"{lemma}/{pos}: {LEVELS[level-1]}, simple={simple_id}, {status}/{relation}")
    return RedirectResponse("/admin?saved=1", 303)
