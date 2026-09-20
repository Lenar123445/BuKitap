"""Prepared reading examples, scoped to the unchanged bundled demo story."""

import asyncio
import json
import re
from functools import lru_cache

from app.analyze import SENTENCE_RE
from app.config import ROOT
from app.scoring import knobs

DEMO_THINK_SECONDS = 6
WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
LABELS = ("Проще", "Ещё проще", "Максимально понятно")


@lru_cache(maxsize=1)
def fixtures():
    pack = json.loads((ROOT / "fixtures/demo_adaptations.json").read_text(encoding="utf-8"))
    books = json.loads((ROOT / "fixtures/demo_books.json").read_text(encoding="utf-8"))
    book = next(book for book in books if book["title"] == pack["title"])
    return pack, [page["text"] for page in book["pages"]]


def _sentence_key(text):
    return text.strip().rstrip(".!?…")


async def thinking_delay():
    # Nonblocking: other reading requests remain responsive during the demo.
    await asyncio.sleep(DEMO_THINK_SECONDS)


async def adapt_demo(page_text, text, state, *, is_demo, selection_start=None):
    pack, pages = fixtures()
    if not is_demo or page_text not in pages:
        return None
    source = text.strip()
    word = pack["words"].get(source.casefold())
    if word and selection_start is not None:
        # A substring of a longer word must not receive another word's fixture.
        offset = selection_start + len(text) - len(text.lstrip())
        if not any(m.start() == offset and m.group() == source for m in WORD_RE.finditer(page_text)):
            return None
        values, explanation = word[:3], word[3]
        if source.casefold() == "ул":
            person = "Булат" if pages.index(page_text) == 1 else "Әминә"
            values = ["ул", "бу малай" if person == "Булат" else "бу кыз", person]
            explanation = f"Здесь местоимение «ул» обозначает героя: {person}."
        kind = "word"
    else:
        sentences = {_sentence_key(row[0]): row[1:] for row in pack["sentences"]}
        matches = list(SENTENCE_RE.finditer(source))
        if not matches or any(_sentence_key(m.group()) not in sentences for m in matches):
            return None
        values = []
        for tier in range(3):
            pieces, cursor = [], 0
            for match in matches:
                leading = match.group()[:len(match.group()) - len(match.group().lstrip())]
                pieces.extend((source[cursor:match.start()], leading,
                               sentences[_sentence_key(match.group())][tier]))
                cursor = match.end()
            pieces.append(source[cursor:])
            values.append("".join(pieces))
        explanation = "Короткие предложения, прямой порядок слов и явные имена вместо местоимений."
        kind = "sentence"
    controls = knobs(state)
    selected = 2 if controls["level"] < 2 else 1 if controls["level"] < 3 else 0
    await thinking_delay()
    return {
        "original": text, "text": values[selected], "validated": True,
        "mode": "auto", "request_mode": "auto", "fail_stage": None,
        "reason_code": "demo_fixture", "engine": "demo_fixture", "cached": False,
        "knobs": controls, "glosses": [], "morph_hints": [],
        "variants": [{"label": label, "text": value} for label, value in zip(LABELS, values)],
        "selected_variant": selected, "variant_kind": kind,
        "message": "" + (
            "Для простых слов и имён показаны пояснения; не каждый вариант заменяет слово в предложении."
            if kind == "word" else explanation),
        "explanation": explanation if kind == "word" else "",
    }
