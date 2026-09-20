#!/usr/bin/env python3
"""Reader regressions against an isolated database, without external AI calls.

Run with PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/browser_reader_regressions.py.
The only generation fixture is a saved, validated rewrite; selections use the real API.
"""

import json
import os
import sqlite3
import time

from playwright.sync_api import expect, sync_playwright

import browser_smoke


def exercise(base, database):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("BROWSER_EXECUTABLE", playwright.chromium.executable_path),
            headless=True,
            env={**os.environ, "LD_LIBRARY_PATH": str(browser_smoke.ROOT / ".runtime/root/usr/lib/x86_64-linux-gnu")
                 + ":" + os.environ.get("LD_LIBRARY_PATH", "")},
        )
        context = browser.new_context(viewport={"width": 1200, "height": 900})
        page = context.new_page()
        errors, requests = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: requests.append(request.post_data_json)
                if request.url.endswith("/api/selection") else None)
        page.goto(base + "/read/1")
        expect(page.locator("#reading-text .word").first).to_be_visible()
        original_paragraphs = page.locator("#reading-text > p").all_text_contents()
        adapted_text = "😀 Китап матур. Китап зур.\n \nБалалар китап укый.\n\nКитаплар бар."
        with sqlite3.connect(database) as connection:
            original = connection.execute("SELECT raw_text FROM pages WHERE doc_id=1 AND page_no=1").fetchone()[0]
            payload = {
                "original": original, "text": adapted_text, "validated": True,
                "glosses": [{"surface": "Балалар", "translation_ru": "дети", "start": adapted_text.index("Балалар")}],
                "morph_hints": [], "message": "Текст упрощён.",
            }
            cursor = connection.execute(
                "INSERT INTO adaptations(doc_id,page_no,scope,knobs_hash,result,validated,created_at) VALUES(1,1,'page','browser-regression',?,1,?)",
                (json.dumps(payload, ensure_ascii=False), int(time.time())),
            )
            payload["adaptation_id"] = cursor.lastrowid
        stream = json.dumps({"type": "result", "result": payload}, ensure_ascii=False) + "\n"
        page.route("**/api/pages/1/1/adapt/stream", lambda route: route.fulfill(
            status=200, content_type="application/x-ndjson", body=stream))
        page.locator("#adapt-page").click()
        expect(page.locator("#reading-text > p")).to_have_count(3)
        expect(page.locator("#reading-text > p").nth(1)).to_have_text("Балалар китап укый.")
        expect(page.locator("#reading-text > p").nth(1).locator("+ .paragraph-hints")).to_contain_text("дети")

        # Repeated words must use the clicked occurrence, including the emoji's single codepoint.
        repeated_word = page.locator("#reading-text > p").first.locator(".word").filter(has_text="Китап").nth(1)
        repeated_word.click()
        with page.expect_response(lambda response: response.url.endswith("/api/selection")) as response:
            page.locator('[data-selection-action="translate"]').click()
        assert response.value.status == 200, response.value.text()
        expect(page.locator("#drawer-content")).to_contain_text("книга")
        assert requests[-1]["selection"] == {"start": adapted_text.index("Китап зур"),
                                               "end": adapted_text.index("Китап зур") + len("Китап"), "text": "Китап"}
        assert requests[-1]["adaptation_id"] == payload["adaptation_id"]
        assert requests[-1]["sentence"] == "Китап зур."
        expect(page.locator("#selection-menu")).to_be_hidden()
        page.locator("#close-drawer").click()

        # Keyboard activation and a different paragraph count do not require original-text mapping.
        last_word = page.locator("#reading-text > p").last.locator(".word").first
        last_word.focus()
        last_word.press("Enter")
        with page.expect_response(lambda response: response.url.endswith("/api/selection")) as response:
            page.locator('[data-selection-action="morph"]').click()
        assert response.value.status == 200, response.value.text()
        expect(page.locator("#drawer-content")).to_contain_text("китап")
        assert requests[-1]["selection"]["start"] == adapted_text.index("Китаплар")
        page.locator("#close-drawer").click()

        # A native multiword selection sends the exact visible range and full paragraph.
        page.evaluate("""() => {
            const words = document.querySelectorAll('#reading-text > p:first-child .word');
            const range = document.createRange();
            range.setStart(words[0].firstChild, 0);
            range.setEnd(words[1].firstChild, words[1].textContent.length);
            const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
            document.dispatchEvent(new Event('selectionchange'));
        }""")
        expect(page.locator("#selection-menu")).to_be_visible()
        with page.expect_response(lambda response: response.url.endswith("/api/selection")) as response:
            page.locator('[data-selection-action="translate"]').click()
        assert response.value.status == 200, response.value.text()
        assert requests[-1]["selection"] == {"start": 2, "end": 13, "text": "Китап матур"}
        page.locator("#close-drawer").click()
        page.evaluate("window.getSelection().removeAllRanges()")

        # Restore changes the actual article, and the saved rewrite can be reopened without generation.
        page.locator("#restore-original").click()
        expect(page.locator("#reading-state")).to_have_text("Оригинальный текст")
        assert page.locator("#reading-text > p").all_text_contents() == original_paragraphs
        page.locator("#adaptation-panel button").click()
        expect(page.locator("#reading-text > p")).to_have_count(3)
        page.locator("#reading-text .word").first.click()
        expect(page.locator("#selection-menu")).to_be_visible()
        page.evaluate("""() => {
            const paragraphs = document.querySelectorAll('#reading-text > p');
            const range = document.createRange();
            range.setStart(paragraphs[0].querySelector('.word').firstChild, 0);
            range.setEnd(paragraphs[1].querySelector('.word').firstChild, 2);
            const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
            document.dispatchEvent(new Event('selectionchange'));
        }""")
        expect(page.locator("#selection-menu")).to_be_hidden()
        page.evaluate("window.getSelection().removeAllRanges()")

        # Closing a loading drawer aborts its request and leaves no stale error/result behind.
        held_routes, failures = [], []
        page.route("**/api/selection", lambda route: held_routes.append(route))
        page.on("requestfailed", lambda request: failures.append(request.failure)
                if request.url.endswith("/api/selection") else None)
        page.locator("#reading-text .word").first.click()
        page.locator('[data-selection-action="translate"]').click()
        expect(page.locator(".drawer-loading")).to_be_visible()
        page.locator("#close-drawer").click()
        page.wait_for_timeout(150)
        assert held_routes and failures, "Closing the drawer must abort the pending request"
        expect(page.locator("#result-drawer")).to_be_hidden()
        for route in held_routes:
            route.abort()
        page.unroute("**/api/selection")

        # Restoring during generation cancels the stream without a late timeout notice.
        page.unroute("**/api/pages/1/1/adapt/stream")
        page.reload()
        held_streams = []
        page.route("**/api/pages/1/1/adapt/stream", lambda route: held_streams.append(route))
        page.locator("#adapt-page").click()
        expect(page.locator("#adapt-page")).to_be_disabled()
        page.locator("#restore-original").click()
        expect(page.locator("#adapt-page")).to_be_enabled()
        expect(page.locator("#reader-notice")).to_be_hidden()
        assert page.locator("#reading-text > p").all_text_contents() == original_paragraphs
        for route in held_streams:
            route.abort()
        assert not errors, errors
        browser.close()
        print("Reader regressions passed: adapted selections, Unicode offsets, restore, cancellation", flush=True)


if __name__ == "__main__":
    browser_smoke.exercise = exercise
    browser_smoke.main()
