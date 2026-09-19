"""One Apertium process per text, with an explicitly limited demo dictionary."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from app.config import settings
from app.db import get_db
from app.lexicon import lookup_many

FIXTURES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "morphology.json"
LOCAL_RUNTIME = Path(__file__).resolve().parents[1] / ".runtime" / "apertium"
WORD_RE = re.compile(r"[^\W\d_]+(?:[-’'][^\W\d_]+)*", re.UNICODE)
UNIT_RE = re.compile(r"\^((?:\\.|[^\^$])*)\$")
TAG_RE = re.compile(r"<[^<>]+>")
_last_error: str | None = None


@dataclass
class Token:
    surface: str
    lemma: str | None
    pos: str | None
    tags: list[str]
    unknown: bool
    ambiguous: bool
    start: int
    end: int


def _binary() -> Path | None:
    configured = getattr(settings, "apertium_bin", "")
    paths = [configured,
        LOCAL_RUNTIME / "usr/share/apertium/apertium-tat/tat.automorf.bin",
        "/usr/share/apertium/apertium-tat/tat.automorf.bin",
        "/usr/local/share/apertium/apertium-tat/tat.automorf.bin",
    ]
    return next((Path(path) for path in paths if path and Path(path).is_file()), None)


def _executable() -> str | None:
    installed = shutil.which("lt-proc")
    local = LOCAL_RUNTIME / "usr/bin/lt-proc"
    return installed or (str(local) if local.is_file() else None)


def _process_env() -> dict[str, str]:
    environment = os.environ.copy()
    library = LOCAL_RUNTIME / "usr/lib/x86_64-linux-gnu"
    if library.is_dir():
        environment["LD_LIBRARY_PATH"] = str(library) + (":" + environment["LD_LIBRARY_PATH"] if environment.get("LD_LIBRARY_PATH") else "")
    return environment


def _fixtures() -> dict:
    if not FIXTURES_PATH.is_file():
        return {}
    try:
        data = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def status() -> dict:
    available = bool(_executable() and _binary())
    return {
        "available": available,
        "mode": "apertium" if available and not _last_error else "fixtures",
        "fixture_words": len(_fixtures()),
        "message": (
            "Морфологический анализатор подключён."
            if available and not _last_error
            else "Демо-словарь: разбор доступен для подготовленных слов. Остальные слова отмечены как неизвестные."
        ),
    }


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


def parse_stream(stream: str, text: str) -> list[Token]:
    """Parse lexical units, preserve offsets, resolve ambiguities in one DB batch."""
    units = []
    cursor = 0
    pairs = set()
    for match in UNIT_RE.finditer(stream):
        fields = re.split(r"(?<!\\)/", match.group(1))
        surface = _unescape(fields[0]).lstrip("*")
        if not surface:
            continue
        start = text.find(surface, cursor)
        if start < 0:
            continue
        end = start + len(surface)
        cursor = end
        # Sentence punctuation and numbers do not count as unknown words.
        if not WORD_RE.search(surface):
            continue
        readings = []
        for field in fields[1:]:
            if not field or field.startswith("*"):
                continue
            tags = TAG_RE.findall(field)
            if not tags:
                continue
            lemma = _unescape(field.split("<", 1)[0])
            pos = tags[0][1:-1]
            if lemma and pos:
                readings.append((lemma, pos, tags[1:]))
                pairs.add((lemma, pos))
        units.append((surface, start, end, readings))
    # Frequency only matters for an actual ambiguity.
    entries = lookup_many(pairs) if any(len(unit[3]) > 1 for unit in units) else {}
    tokens = []
    for surface, start, end, readings in units:
        if not readings:
            tokens.append(Token(surface, None, None, [], True, False, start, end))
            continue
        lemma, pos, tags = min(
            readings,
            key=lambda item: (
                len(item[2]),
                entries.get((item[0], item[1]), {}).get("freq_rank") or 10**12,
            ),
        )
        tokens.append(Token(surface, lemma, pos, tags, False, len(readings) > 1, start, end))
    # Malformed or unsupported units cannot silently disappear from the page.
    covered = {(token.start, token.end) for token in tokens}
    for match in WORD_RE.finditer(text):
        if (match.start(), match.end()) not in covered and not any(
            token.start <= match.start() and token.end >= match.end() for token in tokens
        ):
            tokens.append(Token(match.group(), None, None, [], True, False, match.start(), match.end()))
    return sorted(tokens, key=lambda token: token.start)


def _fixture_analysis(text: str) -> list[Token]:
    fixtures = _fixtures()
    tokens = []
    for match in WORD_RE.finditer(text):
        surface = match.group()
        entry = fixtures.get(surface.casefold()) or fixtures.get(surface)
        known = isinstance(entry, dict) and bool(entry.get("lemma") and entry.get("pos"))
        tags = [f"<{tag.strip('<>')}>" for tag in entry.get("tags", [])] if known else []
        tokens.append(Token(
            surface, entry["lemma"] if known else None, entry["pos"] if known else None,
            tags, not known, False, match.start(), match.end(),
        ))
    return tokens


def analyze(text: str) -> list[Token]:
    global _last_error
    if not text.strip():
        return []
    binary = _binary()
    executable = _executable()
    if binary and executable:
        try:
            # Literal Apertium control characters must not become stream markup.
            escaped = re.sub(r"([\\\[\]{}^$/@<>])", r"\\\1", text)
            result = subprocess.run(
                [executable, "-w", str(binary)], input=escaped,
                capture_output=True, text=True, encoding="utf-8", timeout=15, check=True,
                env=_process_env(),
            )
            if WORD_RE.search(text) and not UNIT_RE.search(result.stdout):
                raise ValueError("Empty Apertium analysis")
            _last_error = None
            return parse_stream(result.stdout, text)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            _last_error = type(exc).__name__
    return _fixture_analysis(text)


def explain(text: str) -> dict:
    tokens = analyze(text)
    entries = lookup_many((token.lemma, token.pos) for token in tokens if not token.unknown)
    tags = list(dict.fromkeys(tag for token in tokens for tag in token.tags))
    with get_db() as db:
        rules = {row["tag"]: dict(row) for row in db.execute(
            "SELECT * FROM morph_rules WHERE tag IN (SELECT value FROM json_each(?))",
            (json.dumps(tags),),
        )} if tags else {}
    result = []
    for token in tokens:
        item = asdict(token)
        item["lemma_ru"] = entries.get((token.lemma, token.pos), {}).get("translation_ru")
        breakdown = []
        if not token.unknown:
            breakdown.append({"part": token.lemma, "title": "Словарная форма", "note": item["lemma_ru"] or "", "example": ""})
        # The analyzer supplies tags, not segmentation. Only show an actual suffix
        # when an allomorph from the rule table matches the right edge exactly.
        remaining = token.surface.casefold()
        parts = {}
        for index in range(len(token.tags) - 1, -1, -1):
            rule = rules.get(token.tags[index], {})
            forms = [part.strip().lstrip("-−") for part in (rule.get("allomorphs") or "").split("/")]
            suffix = next((part for part in sorted(forms, key=len, reverse=True) if part and part != "∅" and remaining.endswith(part)), None)
            if suffix:
                parts[index] = "-" + suffix
                remaining = remaining[:-len(suffix)]
        for index, tag in enumerate(token.tags):
            rule = rules.get(tag)
            if not rule:
                breakdown.append({"part": tag, "title": tag, "note": "Для этого тега пока нет словарного объяснения.", "example": ""})
                continue
            note = " ".join(filter(None, [rule.get("explanation_ru"), rule.get("harmony_note")]))
            breakdown.append({
                "part": parts.get(index) or rule.get("allomorphs") or tag,
                "tag": tag, "title": rule.get("title_ru") or tag, "note": note,
                "example": " — ".join(filter(None, [rule.get("example_tt"), rule.get("example_ru")])),
            })
        item["breakdown"] = breakdown
        result.append(item)
    return {"tokens": result, "mode": status()["mode"]}
