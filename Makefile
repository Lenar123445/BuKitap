SHELL := /bin/bash
.DEFAULT_GOAL := help
PYTHON := .venv/bin/python
PORT ?= 8001

.PHONY: help start stop restart status health logs logs-ai ai-start ai-stop ai-restart models chat dev test seed seed-dictionary seed-levels seed-download seed-corpus seed-stats backup rescue

help:
	@printf '%s\n' 'make start/restart/stop — приложение как служба' 'make status/health/logs — состояние, проверка, логи' 'make ai-start/ai-stop/ai-restart/logs-ai/models/chat — Ollama и модель' 'make dev [PORT=8001] — разработка с autoreload' 'make seed — офлайн-сиды словаря и частот; make seed-corpus — пересчёт скачанного корпуса' 'make seed-download/seed-stats — загрузка корпуса / статистика БД' 'make test/backup — тесты / резервная копия SQLite' 'make rescue — архив кода, БД, OCR и морфологии для запасного запуска'

start restart stop status health logs ai-start ai-stop ai-restart logs-ai:
	@bash scripts/service.sh $@

models:
	@ollama list

chat:
	@ollama run kitapbu-dev --think=false

dev:
	@PORT=$(PORT) bash scripts/run.sh --reload

test:
	@LLM_PROVIDER=mock EMBEDDINGS_ENABLED=false $(PYTHON) -m pytest -q

seed:
	@$(MAKE) --no-print-directory seed-dictionary
	@$(MAKE) --no-print-directory seed-levels

seed-dictionary:
	@$(PYTHON) scripts/seed_dictionary.py

seed-levels:
	@$(PYTHON) scripts/seed_lexicon.py seed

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
