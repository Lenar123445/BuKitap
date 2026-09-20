SHELL := /bin/bash
.DEFAULT_GOAL := help
PYTHON := .venv/bin/python
PORT ?= 8001

.PHONY: help start stop restart status health logs logs-ai ai-start ai-stop ai-restart models chat dev with_ai_token dev-deps test seed seed-dictionary seed-levels seed-lemmas seed-translations seed-simple seed-simple-candidates seed-download seed-corpus seed-stats backup rescue
.PHONY: check-adaptation setup-ollama-tokenizer

check-adaptation:
	@$(PYTHON) scripts/check_adaptation.py --suite --raw-probe --json .runtime/adaptation-report.json

setup-ollama-tokenizer:
	@$(PYTHON) scripts/setup_ollama_tokenizer.py

help:
	@printf '%s\n' 'make start/restart/stop — приложение как служба' 'make status/health/logs — состояние, проверка, логи' 'make ai-start/ai-stop/ai-restart/logs-ai/models/chat — Ollama и модель' 'make dev [PORT=8001] — разработка с autoreload' 'make with_ai_token [PORT=8001] — разработка на внешней модели по AI_API_TOKEN из .env; текст страницы уходит в сторонний сервис (только dev, на службу не влияет)' 'make dev-deps — установить зависимости для тестов' 'make seed — словарь, леммы, машинные переводы, уровни и простые A1/A2 слова; make seed-simple-candidates — кандидаты M:1 для ручной проверки; make seed-corpus — пересчёт скачанного корпуса' 'make seed-download/seed-stats — загрузка корпуса / статистика БД' 'make test/backup — тесты / резервная копия SQLite' 'make rescue — архив кода, БД, OCR и морфологии для запасного запуска'

start restart stop status health logs ai-start ai-stop ai-restart logs-ai:
	@bash scripts/service.sh $@

models:
	@ollama list

chat:
	@ollama run kitapbu-dev --think=false

dev:
	@PORT=$(PORT) bash scripts/run.sh --reload

# The token lives in .env; only this target turns it on, because load_dotenv never
# overrides a variable that is already set in the environment.
with_ai_token:
	@$(PYTHON) scripts/preflight_ai.py
	@AI_TOKEN_ACTIVE=true PORT=$(PORT) bash scripts/run.sh --reload

dev-deps:
	@$(PYTHON) -m pip install -r requirements-dev.txt

# An empty value still counts as set, so these two block whatever .env holds.
test:
	@LLM_PROVIDER=mock EMBEDDINGS_ENABLED=false AI_TOKEN_ACTIVE=false AI_API_TOKEN= $(PYTHON) -m pytest -q

seed:
	@$(MAKE) --no-print-directory seed-dictionary
	@$(MAKE) --no-print-directory seed-lemmas
	@$(MAKE) --no-print-directory seed-translations
	@$(MAKE) --no-print-directory seed-levels
	@$(MAKE) --no-print-directory seed-simple

seed-dictionary:
	@$(PYTHON) scripts/seed_dictionary.py

seed-lemmas:
	@$(PYTHON) scripts/seed_lemmas.py import

seed-translations:
	@$(PYTHON) scripts/seed_translations.py import

seed-simple:
	@$(PYTHON) scripts/seed_simple_words.py

seed-levels:
	@$(PYTHON) scripts/seed_lexicon.py seed

seed-simple-candidates:
	@$(PYTHON) scripts/seed_simple_words.py --candidates

seed-download:
	@$(PYTHON) scripts/seed_lexicon.py download

seed-corpus:
	@$(PYTHON) scripts/seed_lexicon.py extract
	@$(PYTHON) scripts/seed_lexicon.py count
	@$(PYTHON) scripts/seed_lexicon.py levels
	@$(PYTHON) scripts/seed_lexicon.py stats

seed-stats:
	@$(PYTHON) scripts/seed_lexicon.py stats

backup:
	@$(PYTHON) scripts/backup_db.py

rescue:
	@$(PYTHON) scripts/rescue_bundle.py
