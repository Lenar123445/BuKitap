# Архитектура KITAPBU

Приложение для чтения на татарском: текст подстраивается под уровень читателя,
а каждое предложенное упрощение проходит семь проверок, прежде чем попасть на экран.

## Общая схема

```mermaid
graph TB
    subgraph browser["Браузер"]
        UI["Jinja2-шаблоны<br/>reader.html · library.html · profile.html"]
        JS["reader.js · app.js<br/>выделение слова, подсказки,<br/>стрим упрощения, самопроверка"]
    end

    subgraph api["FastAPI"]
        ROUTES["main.py<br/>библиотека, читалка, загрузка,<br/>упрощение, перевод, вопросы"]
        ACC["auth.py · account_routes.py<br/>вход, профиль, уровень, 18+"]
        JOBS["quiz_jobs.py<br/>фоновая подготовка вопросов<br/>на две страницы вперёд"]
    end

    subgraph domain["Предметная логика"]
        ANALYZE["analyze.py<br/>разбор страницы,<br/>кэш со смещениями"]
        ADAPT["adapt.py<br/>упрощение и семь проверок"]
        QUIZ["quiz.py<br/>вопросы и их валидация"]
        SCORE["scoring.py<br/>уровень A1–C2, три оси"]
        LEX["lexicon.py<br/>уровни лемм, синонимы"]
        ING["ingest.py · ocr.py<br/>PDF, фото, текст"]
        TR["translate.py<br/>словарь и Яндекс.Переводчик"]
    end

    subgraph nlp["Локальная лингвистика"]
        MORPH["morph.py<br/>Apertium: разбор и генератор форм"]
        TUGAN["tugantel.py<br/>Tugan Tel API (запасной разбор)"]
        LABSE["LaBSE<br/>проверка сохранения смысла"]
    end

    subgraph llm["Языковые модели"]
        FACTORY["llm/factory.py<br/>ResilientProvider:<br/>здоровье, откат в офлайн"]
        CLOUD["llm/cloud.py<br/>OpenRouter, DeepSeek и др."]
        OLLAMA["llm/ollama.py<br/>локальная модель"]
        MOCK["llm/mock.py<br/>офлайн-заглушка"]
    end

    DB[("SQLite<br/>documents · pages · lexicon<br/>simple_words · adaptations<br/>quiz_questions · reading_sessions<br/>help_events · morph_rules")]

    SEEDS["scripts/<br/>seed_dictionary · seed_lexicon<br/>seed_translations · seed_lemmas<br/>seed_simple_words · admin"]

    UI --> JS
    JS -->|"HTTP + SSE"| ROUTES
    JS --> ACC
    ROUTES --> ANALYZE
    ROUTES --> ADAPT
    ROUTES --> QUIZ
    ROUTES --> ING
    ROUTES --> TR
    ROUTES --> JOBS
    JOBS --> QUIZ
    ACC --> SCORE
    ADAPT --> SCORE
    ADAPT --> LEX
    ADAPT --> MORPH
    ADAPT --> LABSE
    ADAPT --> FACTORY
    QUIZ --> LABSE
    QUIZ --> FACTORY
    ANALYZE --> MORPH
    ANALYZE --> LEX
    MORPH -.->|"если недоступен"| TUGAN
    FACTORY --> CLOUD
    FACTORY --> OLLAMA
    FACTORY -.->|"модель офлайн"| MOCK
    TR -->|"tt→ru"| YANDEX["Яндекс.Переводчик"]
    ING -->|"скан и фото"| VISION["Яндекс OCR / Tesseract"]
    CLOUD -->|"через прокси"| OR["OpenRouter"]

    ANALYZE --> DB
    ADAPT --> DB
    QUIZ --> DB
    SCORE --> DB
    LEX --> DB
    ACC --> DB
    SEEDS --> DB

    classDef ext fill:#f3efe6,stroke:#b9a88a
    class YANDEX,VISION,OR ext
```

## Упрощение страницы: словарь раньше модели

Ключевое решение проекта: сначала работают детерминированные замены по словарю,
модель вызывается только там, где словаря не хватает, и её ответ всё равно
проверяется. Ни один вариант не попадает читателю, не пройдя все семь проверок.

```mermaid
flowchart TD
    START["Читатель нажал<br/>«Упростить страницу»"] --> CACHE{"Есть в кэше<br/>для этого уровня?"}
    CACHE -->|да| SHOW["Показать упрощённый текст"]
    CACHE -->|нет| SPLIT["Разбить страницу на блоки<br/>по абзацам и строкам"]
    SPLIT --> DICT["Подставить одобренные синонимы,<br/>форму строит генератор Apertium"]
    DICT --> ENOUGH{"Сложные слова<br/>остались?"}
    ENOUGH -->|нет| GATES
    ENOUGH -->|да| MODEL["Запрос к модели:<br/>заменить слова и упростить фразы"]
    MODEL --> GATES{"Семь проверок"}
    GATES -->|"прошло"| SAVE["Сохранить в кэш"] --> SHOW
    GATES -->|"не прошло"| RETRY{"Была вторая<br/>попытка?"}
    RETRY -->|нет| FEEDBACK["Сообщить модели причину отказа"] --> MODEL
    RETRY -->|да| FALL["Показать оригинал<br/>с переводами слов<br/>и честной причиной"]
```

### Семь проверок

| № | Что проверяет | Чем |
|---|---|---|
| 1 | Слова существуют и разобраны | Apertium |
| 2 | Сложные слова заменены на предложенные | словарь `simple_words` |
| 3 | Числа и отрицания не изменились | разбор и цифры текста |
| 4 | Имена собственные не изменились | разбор |
| 5 | Смысл сохранён | LaBSE, косинус ≥ 0,80 |
| 6 | Объём не уехал | длина текста |
| 7 | Вариант не стал сложнее | уровни лемм |

## Оценка уровня читателя

```mermaid
flowchart LR
    subgraph inputs["Три входа"]
        MANUAL["Ручной выбор<br/>при регистрации<br/>или в профиле"]
        TEST["Скрининг:<br/>10 вопросов,<br/>по два на A1–C1"]
        READ["Чтение:<br/>ответы на вопросы<br/>и обращения за помощью"]
    end
    MANUAL --> LEVEL["level 1.0–6.0<br/>полоса = округление"]
    TEST --> LEVEL
    READ --> AXES["Три оси:<br/>лексика · смысл · грамматика<br/>скользящее среднее α = 0,3"]
    AXES --> LEVEL
    LEVEL --> KNOBS["knobs:<br/>порог сложности слова,<br/>длина предложения,<br/>доля грамматических подсказок"]
    KNOBS --> ADAPT2["Упрощение и подсказки<br/>на этой странице"]
```

Уровень двигается на 0,15 за ответ, верный ответ его никогда не снижает.
Три обращения за помощью на одной странице читаются как несданная проверка лексики:
страница отдаётся на уровень ниже, а ставка по лексике снижается один раз.

## Данные и их происхождение

```mermaid
graph LR
    WIKI["Дамп татарской Википедии"] -->|частотность| LEVELS["Уровень леммы 1–6"]
    APER["Словарь apertium-tat-rus"] -->|переводы| LEXDB[("lexicon<br/>35 798 лемм")]
    APERMONO["Монословарь apertium-tat"] -->|новые леммы| LEXDB
    YA["Яндекс.Переводчик"] -->|машинные переводы| LEXDB
    LEVELS --> LEXDB
    LEXDB -->|"леммы A1–A2"| SIMPLE[("simple_words")]
    LEXDB -->|"совпадение смысла"| CAND["Кандидаты замен"]
    CAND -->|"близость LaBSE ≥ 0,80"| APPROVED[("Одобренные замены")]
    CAND -->|"ручная вычитка<br/>scripts/admin.py"| APPROVED
    APPROVED --> SIMPLE
```

Важная оговорка: уровни лемм это продуктовая оценка по частотности корпуса,
а не официальный CEFR. Поле `level_source` отличает частотную оценку от
редакторской, а `translation_source` отличает словарный перевод от машинного.

## Чем это запускается

| Команда | Что делает |
|---|---|
| `make dev` | локальный запуск, модель не вызывается наружу |
| `make with_ai_token` | то же плюс внешняя модель по ключу из `.env` |
| `make seed` | словари, уровни, простые слова, переводы |
| `make test` | весь набор тестов на заглушках, без сети |
| `scripts/admin.py` | отметка 18+, жанр текста, подтверждение замен |
