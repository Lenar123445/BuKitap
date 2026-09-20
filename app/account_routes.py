"""Profile and a short placement screen. Moderation lives in scripts/admin.py; there is no web admin."""
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from app import auth
from app.account_schema import GENRES, LEVELS, apply_level, parse_birth_year, parse_genres, parse_level, split_genres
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


@router.get("/profile")
def profile(request: Request):
    user = auth.ensure_user(request)
    with get_db() as conn:
        state = dict(conn.execute("SELECT * FROM user_state WHERE user_id=?", (user["id"],)).fetchone())
        sessions = [dict(row) for row in conn.execute("""SELECT s.*,d.title,d.page_count FROM reading_sessions s
            JOIN documents d ON d.id=s.doc_id WHERE s.user_id=? ORDER BY s.created_at DESC LIMIT 50""", (user["id"],))]
    notice = {"level": "Уровень обновлён. Он учтён и в уже начатых историях.",
              "genres": "Любимые жанры сохранены. Библиотека покажет их первыми.",
              "birth_year": "Год рождения сохранён. Изменить его нельзя.",
              "placement": "Ориентировочный уровень сохранён. Его можно уточнить вручную.",
              "reset": "Общий уровень и показатели сброшены. Отдельные сеансы сохранены."}.get(request.query_params.get("saved", ""))
    return render(request, "profile.html", user=user, state=state, sessions=sessions, levels=LEVELS,
                  genres=GENRES, chosen_genres=split_genres(user["genres"]), notice=notice,
                  current_year=time.gmtime().tm_year)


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


@router.post("/profile/genres")
async def set_genres(request: Request):
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    user = auth.ensure_user(request)
    try:
        genres = parse_genres(form.getlist("genres"))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with get_db() as conn:
        conn.execute("UPDATE users SET genres=? WHERE id=?", (",".join(genres), user["id"]))
    return RedirectResponse("/profile?saved=genres", 303)


@router.post("/profile/birth-year")
async def set_birth_year(request: Request):
    """Set once and never changed, so the 18+ gate cannot be toggled; guests stay minors."""
    form = await request.form()
    auth.check_csrf(request, str(form.get("csrf_token", "")))
    user = auth.ensure_user(request)
    if user["is_guest"]:
        raise HTTPException(403, "Год рождения указывают только зарегистрированные читатели.")
    if user["birth_year"] is not None:
        raise HTTPException(400, "Год рождения уже указан и не меняется.")
    try:
        year = parse_birth_year(form.get("birth_year"))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    with get_db() as conn:
        changed = conn.execute("UPDATE users SET birth_year=? WHERE id=? AND birth_year IS NULL", (year, user["id"])).rowcount
    if not changed:
        raise HTTPException(400, "Год рождения уже указан и не меняется.")
    return RedirectResponse("/profile?saved=birth_year", 303)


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
