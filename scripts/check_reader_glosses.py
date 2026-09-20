#!/usr/bin/env python3
"""Translations are next to the text at load; grammar appears only on request and only folded."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
GRAMMAR_WORDS = ('падеж', 'лицо', 'число', 'глагол', 'аффикс')
SERVER_ENV = {'LLM_PROVIDER': 'mock', 'MORPH_PROVIDER': 'apertium', 'EMBEDDINGS_ENABLED': 'false',
              'AI_TOKEN_ACTIVE': 'false', 'AI_API_TOKEN': '', 'YANDEX_API_KEY': '', 'YANDEX_FOLDER_ID': '',
              'OCR_PROVIDER': 'tesseract'}


def main():
    with tempfile.TemporaryDirectory(prefix='kitapbu-glosses-') as temporary:
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        with open(Path(temporary) / 'server.log', 'w+') as log:
            server = subprocess.Popen(
                [sys.executable, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', str(port)],
                cwd=ROOT, env={**os.environ, **SERVER_ENV, 'DB_PATH': str(Path(temporary) / 'app.db')}, stdout=log, stderr=log)
            try:
                wait_for(base, server, log)
                exercise(base)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)


def wait_for(base, server, log):
    for _ in range(100):
        try:
            with urllib.request.urlopen(base + '/health', timeout=1):
                return
        except OSError:
            if server.poll() is not None:
                log.seek(0)
                raise RuntimeError(log.read())
            time.sleep(.1)
    raise RuntimeError('Server did not start')


def gloss_keys(page, selector):
    return page.evaluate(
        "selector => Array.from(document.querySelectorAll(selector + ' .gloss-item'))"
        ".map(item => item.firstElementChild.textContent + ':' + item.lastElementChild.textContent)", selector)


def assert_no_grammar(page):
    visible = page.locator('#reading-text, #adaptation-panel, #page-glosses').all_inner_texts()
    text = '\n'.join(visible).lower()
    leaked = [word for word in GRAMMAR_WORDS if word in text]
    assert not leaked, f'grammar text visible before it was requested: {leaked}'


def exercise(base):
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get('BROWSER_EXECUTABLE', p.chromium.executable_path), headless=True)
        page = browser.new_page(viewport={'width': 1200, 'height': 900})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(base)
        page.locator('.read-link').first.click()
        expect(page.locator('#reading-text .word').first).to_be_visible()

        glosses = page.locator('#reading-text .paragraph-glosses')
        expect(glosses.first).to_be_visible()
        loaded = gloss_keys(page, '.paragraph-glosses')
        assert loaded and all(':' in key and key.split(':', 1)[1] for key in loaded), loaded
        assert page.locator('.morph-hints, .morph-hints-toggle, .paragraph-hints').count() == 0
        assert_no_grammar(page)
        print(f'At load: {glosses.count()} paragraph blocks, translations {loaded}', flush=True)

        page.locator('#adapt-page').click()
        expect(page.locator('#reading-state')).to_have_text('Оригинал с подсказками')
        toggles = page.locator('details.morph-hints-toggle')
        assert toggles.count() > 0, 'grammar must be offered after the explicit request'
        for index in range(toggles.count()):
            assert toggles.nth(index).get_attribute('open') is None, 'grammar must start folded'
        expect(page.locator('.morph-hints').first).to_be_hidden()
        assert_no_grammar(page)
        assert glosses.count() > 0, 'load-time translations must survive the adaptation'
        for paragraph in page.locator('#reading-text p[data-paragraph]').all():
            keys = paragraph.evaluate(
                "p => { const keys = []; let node = p.nextElementSibling;"
                " while (node && node.tagName === 'ASIDE') { node.querySelectorAll('.gloss-list:not(.morph-hints) .gloss-item')"
                ".forEach(item => keys.push(item.firstElementChild.textContent + ':' + item.lastElementChild.textContent));"
                " node = node.nextElementSibling; } return keys; }")
            assert len(keys) == len(set(keys)), f'duplicate translation under a paragraph: {keys}'

        toggles.first.locator('summary').click()
        expect(page.locator('.morph-hints').first).to_be_visible()
        print('After the request: grammar folded, one translation per word', flush=True)

        page.locator('#restore-original').click()
        expect(page.locator('#reading-state')).to_have_text('Оригинальный текст')
        assert page.locator('.paragraph-hints').count() == 0
        assert gloss_keys(page, '.paragraph-glosses') == loaded, 'restoring the original must keep the translations'

        page.locator('#next-page-direct').click()
        expect(page.locator('#page-number')).to_have_text('2')
        expect(page.locator('#reading-text .paragraph-glosses').first).to_be_visible()
        assert_no_grammar(page)
        assert not errors, errors
        browser.close()
        print('Reader glosses check passed', flush=True)


if __name__ == '__main__':
    main()
