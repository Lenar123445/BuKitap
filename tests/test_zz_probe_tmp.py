import os

import pytest

from app import translate
from app.config import Settings, settings


def test_probe_env_visibility():
    print("\nPROBE env AI_API_TOKEN=", repr(os.environ.get("AI_API_TOKEN")))
    print("PROBE env AI_TOKEN_ACTIVE=", repr(os.environ.get("AI_TOKEN_ACTIVE")))
    print("PROBE env YANDEX_API_KEY=", repr(os.environ.get("YANDEX_API_KEY")))
    print("PROBE fresh Settings().ai_api_token=", repr(Settings().ai_api_token))
    print("PROBE settings.ai_api_token (patched)=", repr(settings.ai_api_token))
    print("PROBE settings.yandex_api_key=", repr(settings.yandex_api_key))


def test_probe_yandex_egress_is_fused(monkeypatch, tmp_path):
    """Does the network fuse also catch translate.py when a proxy is configured?"""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setattr(settings, "yandex_api_key", "REAL-LOOKING-KEY")
    monkeypatch.setattr(settings, "yandex_folder_id", "folder")
    monkeypatch.setattr(translate, "FIXTURES_PATH", tmp_path / "nope.json")

    import asyncio

    with pytest.raises(AssertionError) as exc:
        asyncio.run(translate.translate_text("абсолютно уникальный текст для пробы 4711", "tt-ru"))
    print("\nPROBE fuse fired:", exc.value)
