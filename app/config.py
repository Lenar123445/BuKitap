"""Configuration shared by the server and maintenance scripts."""
from dataclasses import dataclass, field
import os
from pathlib import Path
import secrets

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _path(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


def _secret() -> str:
    if os.getenv("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    directory = _path(os.getenv("DB_PATH", "data/app.db")).parent
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ".session-secret"
    try:
        with open(path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
            file.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
    return path.read_text().strip()


@dataclass
class Settings:
    db_path: Path = field(default_factory=lambda: _path(os.getenv("DB_PATH", "data/app.db")))
    secret_key: str = field(default_factory=_secret)
    cookie_secure: bool = os.getenv("COOKIE_SECURE", "false").lower() == "true"
    llm_provider: str = os.getenv("LLM_PROVIDER", "mock")
    llm_base_url: str = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    llm_model: str = os.getenv("LLM_MODEL", "local")
    llm_timeout: float = float(os.getenv("LLM_TIMEOUT", "60"))
    ollama_num_ctx: int = int(os.getenv("OLLAMA_NUM_CTX", "4096"))
    ollama_num_thread: int = int(os.getenv("OLLAMA_NUM_THREAD", "8"))
    ollama_num_gpu: int = int(os.getenv("OLLAMA_NUM_GPU", "0"))
    ollama_num_batch: int = int(os.getenv("OLLAMA_NUM_BATCH", "128"))
    ollama_keep_alive: str = os.getenv("OLLAMA_KEEP_ALIVE", "30m")
    ollama_tokenizer_path: str = os.getenv("OLLAMA_TOKENIZER_PATH", "")
    embedding_threads: int = int(os.getenv("EMBEDDING_THREADS", "4"))
    yandex_api_key: str = os.getenv("YANDEX_API_KEY", "")
    yandex_folder_id: str = os.getenv("YANDEX_FOLDER_ID", "")
    # A separate service account for Vision OCR (role ai.vision.user); falls back to the translate key.
    yandex_vision_api_key: str = os.getenv("YANDEX_VISION_API_KEY", "")
    ocr_provider: str = os.getenv("OCR_PROVIDER", "tesseract")
    yandex_ocr_timeout: float = float(os.getenv("YANDEX_OCR_TIMEOUT", "40"))
    apertium_bin: str = os.getenv("APERTIUM_BIN", "/usr/share/apertium/apertium-tat/tat.automorf.bin")
    morph_provider: str = os.getenv("MORPH_PROVIDER", "apertium")
    tugantel_morph_url: str = os.getenv("TUGANTEL_MORPH_URL", "https://tugantel.tatar/new2022/morph?json=data")
    tugantel_morph_timeout: float = float(os.getenv("TUGANTEL_MORPH_TIMEOUT", "5"))
    tesseract_lang: str = os.getenv("TESSERACT_LANG", "tat_cyrl")
    max_upload_mb: int = int(os.getenv("MAX_UPLOAD_MB", "20"))
    # A source page longer than this is split into balanced parts; a page is what the model rewrites in one go.
    page_words: int = int(os.getenv("PAGE_WORDS", "150"))
    embeddings_enabled: bool = os.getenv("EMBEDDINGS_ENABLED", "false").lower() == "true"
    # Where scripts/setup_embeddings.py puts the weights. A hub id would need a populated
    # huggingface cache, because inference loads with local_files_only and fails silently without it.
    embedding_model: str = os.getenv("EMBEDDING_MODEL", str(ROOT / ".runtime/models/LaBSE"))
    # Read per instance, not once per class, so `make with_ai_token` and the tests can both be verified.
    ai_token_active: bool = field(default_factory=lambda: os.getenv("AI_TOKEN_ACTIVE", "false").lower() == "true")
    ai_api_token: str = field(default_factory=lambda: os.getenv("AI_API_TOKEN", "").strip())
    ai_base_url: str = field(default_factory=lambda: os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1").strip())
    ai_model: str = field(default_factory=lambda: os.getenv("AI_MODEL", "deepseek/deepseek-v3.2").strip())
    ai_auth_scheme: str = field(default_factory=lambda: os.getenv("AI_AUTH_SCHEME", "Bearer").strip())
    ai_timeout: float = field(default_factory=lambda: float(os.getenv("AI_TIMEOUT", "60")))
    # Route the cloud model through HTTPS_PROXY from the environment (OpenRouter geo-blocks some regions).
    ai_trust_proxy: bool = field(default_factory=lambda: os.getenv("AI_TRUST_PROXY", "false").lower() == "true")
    # OpenRouter picks the cheapest endpoint by default; "latency" or "throughput" picks the fastest. Empty = default.
    ai_provider_sort: str = field(default_factory=lambda: os.getenv("AI_PROVIDER_SORT", "latency").strip())


settings = Settings()
