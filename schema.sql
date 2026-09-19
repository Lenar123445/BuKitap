-- Адаптив уку — схема БД (SQLite)
-- Применять: sqlite3 data/app.db < data/schema.sql

PRAGMA journal_mode = WAL;
PRAGMA synchronous  = NORMAL;
PRAGMA foreign_keys = ON;

-- ============================================================
-- ЛЕКСИКА И ПРАВИЛА
-- ============================================================

CREATE TABLE IF NOT EXISTS simple_words (
  id INTEGER PRIMARY KEY,
  lemma TEXT NOT NULL,
  pos TEXT NOT NULL,
  level INTEGER NOT NULL CHECK(level IN (1,2)),
  translation_ru TEXT,
  source TEXT,
  UNIQUE(lemma,pos)
);

CREATE TABLE IF NOT EXISTS lexicon (
  lemma          TEXT    NOT NULL,
  pos            TEXT    NOT NULL,
  level          INTEGER NOT NULL DEFAULT 6,   -- 1..6 = A1..C2
  freq_rank      INTEGER,
  freq_abs       INTEGER,
  translation_ru TEXT,
  morph_weight   REAL    DEFAULT 0,            -- средн. число аффиксальных тегов
  source         TEXT,                         -- 'wiki' | 'yandex' | 'manual' | 'apertium-tat-rus@revision'
  updated_at     INTEGER,
  simple_word_id INTEGER REFERENCES simple_words(id) ON DELETE SET NULL,
  level_source TEXT NOT NULL DEFAULT 'frequency-estimate',
  level_reviewed INTEGER NOT NULL DEFAULT 0,
  mapping_status TEXT NOT NULL DEFAULT 'none',
  mapping_relation TEXT NOT NULL DEFAULT 'synonym',
  PRIMARY KEY (lemma, pos)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_lexicon_level ON lexicon(level);
CREATE INDEX IF NOT EXISTS idx_lexicon_rank  ON lexicon(freq_rank);
CREATE INDEX IF NOT EXISTS idx_lexicon_tr    ON lexicon(translation_ru, pos);

CREATE TABLE IF NOT EXISTS simplify (
  hard_lemma   TEXT    NOT NULL,
  pos          TEXT    NOT NULL,
  simple_lemma TEXT    NOT NULL,
  level_drop   INTEGER,
  confidence   REAL    DEFAULT 0.5,
  verified     INTEGER DEFAULT 0,              -- 1 = вычитано человеком
  PRIMARY KEY (hard_lemma, pos, simple_lemma)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_simplify_lookup
  ON simplify(hard_lemma, pos, verified DESC, confidence DESC);

CREATE TABLE IF NOT EXISTS morph_rules (
  tag            TEXT PRIMARY KEY,             -- '<pl>', '<loc>', '<px1sg>' ...
  category       TEXT,
  title_ru       TEXT,
  title_tt       TEXT,
  allomorphs     TEXT,
  explanation_ru TEXT,
  harmony_note   TEXT,
  example_tt     TEXT,
  example_ru     TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS translation_cache (
  src_hash  TEXT PRIMARY KEY,
  direction TEXT,                              -- 'tt-ru' | 'ru-tt'
  src_text  TEXT,
  dst_text  TEXT,
  ts        INTEGER
) WITHOUT ROWID;

-- ============================================================
-- ПОЛЬЗОВАТЕЛИ И ПРОГРЕСС
-- ============================================================

CREATE TABLE IF NOT EXISTS users (
  id         INTEGER PRIMARY KEY,
  login      TEXT UNIQUE NOT NULL,
  pw_hash    TEXT NOT NULL,
  created_at INTEGER
);

CREATE TABLE IF NOT EXISTS user_state (
  user_id            INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  level              REAL    DEFAULT 2.0,      -- 1.0 .. 6.0
  rate_concrete      REAL    DEFAULT 0.5,
  rate_gist          REAL    DEFAULT 0.5,
  rate_grammar       REAL    DEFAULT 0.5,
  attempts_concrete  INTEGER DEFAULT 0,
  attempts_gist      INTEGER DEFAULT 0,
  attempts_grammar   INTEGER DEFAULT 0,
  updated_at         INTEGER
);

CREATE TABLE IF NOT EXISTS reading_sessions (
  id                INTEGER PRIMARY KEY,
  user_id           INTEGER REFERENCES users(id) ON DELETE CASCADE,
  doc_id            INTEGER REFERENCES documents(id) ON DELETE CASCADE,
  isolated          INTEGER DEFAULT 0,         -- 1 = не учитывать глобальный прогресс
  level             REAL    DEFAULT 2.0,
  rate_concrete     REAL    DEFAULT 0.5,
  rate_gist         REAL    DEFAULT 0.5,
  rate_grammar      REAL    DEFAULT 0.5,
  attempts_concrete INTEGER DEFAULT 0,
  attempts_gist     INTEGER DEFAULT 0,
  attempts_grammar  INTEGER DEFAULT 0,
  last_page         INTEGER DEFAULT 1,
  created_at        INTEGER,
  UNIQUE (user_id, doc_id)
);

-- ============================================================
-- ДОКУМЕНТЫ
-- ============================================================

CREATE TABLE IF NOT EXISTS documents (
  id          INTEGER PRIMARY KEY,
  owner_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
  title       TEXT,
  source_type TEXT,                            -- 'pdf' | 'image' | 'text'
  page_count  INTEGER DEFAULT 0,
  is_demo     INTEGER DEFAULT 0,
  audience    TEXT NOT NULL DEFAULT 'adults',
  content_rating TEXT NOT NULL DEFAULT 'unreviewed',
  created_at  INTEGER
);

CREATE TABLE IF NOT EXISTS pages (
  doc_id   INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  page_no  INTEGER NOT NULL,
  raw_text TEXT,
  PRIMARY KEY (doc_id, page_no)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS page_analysis (
  doc_id  INTEGER NOT NULL,
  page_no INTEGER NOT NULL,
  payload TEXT,                                -- JSON, см. SPEC §7
  ts      INTEGER,
  PRIMARY KEY (doc_id, page_no)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS adaptations (
  id         INTEGER PRIMARY KEY,
  doc_id     INTEGER,
  page_no    INTEGER,
  user_id    INTEGER,
  scope      TEXT,                             -- 'page' | 'selection'
  knobs_hash TEXT,                             -- хэш вектора ручек — ключ кэша
  comment    TEXT,
  result     TEXT,                             -- JSON
  validated  INTEGER DEFAULT 0,                -- 0 = отдан фолбэк
  fail_stage INTEGER,                          -- номер провалившейся проверки
  created_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_adapt_lookup
  ON adaptations(doc_id, page_no, user_id, knobs_hash);

-- ============================================================
-- ВОПРОСЫ И ОТВЕТЫ
-- ============================================================

CREATE TABLE IF NOT EXISTS quiz_questions (
  id           INTEGER PRIMARY KEY,
  doc_id       INTEGER,
  page_no      INTEGER,
  axis         TEXT,                           -- 'concrete' | 'gist' | 'grammar'
  prompt       TEXT,
  options      TEXT,                           -- JSON: [{"id":"a","text":"..."}]
  correct_id   TEXT,
  explanation  TEXT,
  generated_by TEXT,                           -- 'llm' | 'rules'
  language     TEXT NOT NULL DEFAULT 'tt',
  created_at   INTEGER
);

CREATE INDEX IF NOT EXISTS idx_quiz_page ON quiz_questions(doc_id, page_no);

CREATE TABLE IF NOT EXISTS quiz_answers (
  id          INTEGER PRIMARY KEY,
  question_id INTEGER REFERENCES quiz_questions(id) ON DELETE CASCADE,
  user_id     INTEGER,
  session_id  INTEGER REFERENCES reading_sessions(id) ON DELETE CASCADE,
  chosen_id   TEXT,
  is_correct  INTEGER,
  ts          INTEGER
);

CREATE INDEX IF NOT EXISTS idx_answers_session ON quiz_answers(session_id, ts);
