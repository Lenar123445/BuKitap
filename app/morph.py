"""One Apertium process per text, with an explicitly limited demo dictionary."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from app import tugantel
from app.config import settings
from app.db import get_db
from app.lexicon import lookup_many

FIXTURES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "morphology.json"
LOCAL_RUNTIME = Path(__file__).resolve().parents[1] / ".runtime" / "apertium"
WORD_RE = re.compile(r"[^\W\d_]+(?:[-’'][^\W\d_]+)*", re.UNICODE)
UNIT_RE = re.compile(r"\^((?:\\.|[^\^$])*)\$")
TAG_RE = re.compile(r"<[^<>]+>")
_last_error: str | None = None
_last_provider: str | None = None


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


def _generator_binary() -> Path | None:
    """Use the generator shipped alongside the selected Tatar analyzer."""
    analyzer = _binary()
    if analyzer is None:
        return None
    generator = analyzer.with_name(analyzer.name.replace(".automorf.", ".autogen."))
    return generator if generator != analyzer and generator.is_file() else None


VALENCY_TAGS = ("<tv>", "<iv>")


def generate_form(lemma: str, pos: str, tags: list[str], *, surface: str = "") -> str | None:
    """Inflect a replacement even when it differs in valency from the word it stands for.

    Transitivity belongs to the verb, not to the grammatical form the sentence needs: сайра is
    intransitive and җырла transitive, so asking the generator for җырла<iv><prc_impf> fails and the
    sanctioned replacement silently disappears. Retry with the valency swapped, then without it.
    """
    form = _generate_exact(lemma, pos, tags, surface=surface)
    if form is not None or not any(tag in VALENCY_TAGS for tag in tags):
        return form
    core = [tag for tag in tags if tag not in VALENCY_TAGS]
    swapped = ["<tv>" if tag == "<iv>" else "<iv>" for tag in tags if tag in VALENCY_TAGS] + core
    for attempt in (swapped, core):
        form = _generate_exact(lemma, pos, attempt, surface=surface)
        if form is not None:
            return form
    return None


def _generate_exact(lemma: str, pos: str, tags: list[str], *, surface: str = "") -> str | None:
    """Inflect one dictionary word locally, preserving the source capitalization.

    Unsupported readings return ``None``. Apertium's ``#``/``@`` failure markers,
    multiple alternatives and malformed lexical units must never become text.
    This deliberately accepts single words only; it does not guess suffixes or
    reinterpret analyses from a different morphology provider.
    """
    if (not isinstance(lemma, str) or not WORD_RE.fullmatch(lemma)
            or not isinstance(pos, str) or not re.fullmatch(r"[a-z]+", pos)
            or not isinstance(tags, (list, tuple))
            or any(not isinstance(tag, str) or not re.fullmatch(r"<[a-z0-9_]+>", tag) for tag in tags)):
        return None
    binary = _generator_binary()
    executable = _executable()
    if binary is None or executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "-g", str(binary)],
            input=f"^{lemma}<{pos}>{''.join(tags)}$",
            capture_output=True, text=True, encoding="utf-8", timeout=5,
            check=True, env=_process_env(),
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    generated = result.stdout.strip()
    if not WORD_RE.fullmatch(generated):
        return None
    if surface.isupper():
        return generated.upper()
    if surface[:1].isupper():
        return generated[:1].upper() + generated[1:]
    return generated


def _process_env() -> dict[str, str]:
    environment = os.environ.copy()
    library = LOCAL_RUNTIME / "usr/lib/x86_64-linux-gnu"
    if library.is_dir():
        environment["LD_LIBRARY_PATH"] = str(library) + (":" + environment["LD_LIBRARY_PATH"] if environment.get("LD_LIBRARY_PATH") else "")
    return environment


def generate(lemma: str, pos: str, tags: list[str]) -> str | None:
    """Inflect a lemma with Apertium's generator: җырла + <tv><prc_impf> → җырлый. None when it is unsure."""
    executable, analyser = _executable(), _binary()
    if not executable or analyser is None:
        return None
    generator = analyser.with_name("tat.autogen.bin")
    if not generator.is_file():
        return None
    unit = f"^{lemma}<{pos}>{''.join(tags)}$"
    try:
        result = subprocess.run([executable, "-g", str(generator)], input=unit + "\n", capture_output=True,
                                text=True, encoding="utf-8", env=_process_env(), timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    form = result.stdout.strip()
    # '#' and '*' mark a form the generator could not build; anything but one word is not a safe swap.
    if result.returncode or not form or form[0] in "#*@" or not WORD_RE.fullmatch(form):
        return None
    return form


def _fixtures() -> dict:
    if not FIXTURES_PATH.is_file():
        return {}
    try:
        data = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def status() -> dict:
    apertium_available = bool(
        _executable() and _binary()
    )

    configured_provider = getattr(
        settings,
        "morph_provider",
        "tugantel",
    )

    mode = (
        _last_provider
        or configured_provider
    )

    if mode == "tugantel":
        message = (
            "Морфологический анализ: Tugan Tel. "
            "Apertium используется как fallback."
        )

    elif mode == "apertium":
        message = (
            "Морфологический анализ: локальный Apertium."
        )

    else:
        message = (
            "Демо-словарь: основной морфологический "
            "анализатор недоступен."
        )

    return {
        "available": (
            configured_provider == "tugantel"
            or apertium_available
        ),
        "mode": mode,
        "fallback_available": apertium_available,
        "fixture_words": len(_fixtures()),
        "last_error": _last_error,
        "message": message,
    }


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


def _fill_missing_tokens(tokens: list[Token], text: str) -> list[Token]:
    """Keep words omitted by a provider, scanning ordered token spans once.

    A provider may emit a single lexical unit covering multiple source words;
    these must not reappear as unknown words. Both parsers advance a source
    cursor, so the input tokens are already ordered by their start offset.
    """
    known = iter(tokens)
    token = next(known, None)
    covered_until = 0
    missing = []
    for match in WORD_RE.finditer(text):
        while token is not None and token.start <= match.start():
            covered_until = max(covered_until, token.end)
            token = next(known, None)
        if covered_until < match.end():
            missing.append(Token(match.group(), None, None, [], True, False, match.start(), match.end()))
    return sorted([*tokens, *missing], key=lambda token: token.start)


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
    return _fill_missing_tokens(tokens, text)

def parse_tugantel(
    units: list[tugantel.Unit],
    text: str,
) -> list[Token]:
    """Convert Tugan Tel units and resolve ambiguous readings using the lexicon.

    Tugan Tel can return several analyses for one surface form.  Prefer a reading
    that exists in our lexicon, then the morphologically simpler reading, then the
    more frequent lemma.  API order is only the final tie-breaker.
    """
    parsed = []
    pairs = set()
    cursor = 0

    for unit in units:
        match = re.compile(re.escape(unit.surface), flags=re.IGNORECASE).search(text, cursor)
        if match is None:
            continue
        start = match.start()
        end = match.end()
        cursor = end
        surface = text[start:end]
        if not WORD_RE.search(surface):
            continue
        readings = list(unit.readings)
        for reading in readings:
            if reading.lemma and reading.pos:
                pairs.add((reading.lemma, reading.pos))
        parsed.append((surface, start, end, readings))

    entries = lookup_many(pairs) if any(len(item[3]) > 1 for item in parsed) else {}
    tokens: list[Token] = []
    for surface, start, end, readings in parsed:
        if not readings:
            tokens.append(Token(surface, None, None, [], True, False, start, end))
            continue

        indexed = list(enumerate(readings))
        _, reading = min(
            indexed,
            key=lambda item: (
                0 if (item[1].lemma, item[1].pos) in entries else 1,
                len(item[1].tags),
                entries.get((item[1].lemma, item[1].pos), {}).get("freq_rank") or 10**12,
                item[0],
            ),
        )
        tokens.append(Token(
            surface=surface,
            lemma=reading.lemma,
            pos=reading.pos,
            tags=reading.tags,
            unknown=False,
            ambiguous=len(readings) > 1,
            start=start,
            end=end,
        ))

    return _fill_missing_tokens(tokens, text)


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


class ApertiumUnavailableError(RuntimeError):
    """Raised when deterministic local Apertium analysis cannot be produced."""


def analyze_apertium(text: str) -> list[Token]:
    """Analyze with local Apertium only, without mutating global provider status.

    Validation uses this path so repeated checks do not depend on the external
    Tugan Tel response or on process-wide provider state.
    """
    if not text.strip():
        return []

    binary = _binary()
    executable = _executable()
    if not binary or not executable:
        raise ApertiumUnavailableError("Local Apertium is unavailable")

    try:
        escaped = re.sub(r"([\\\[\]{}^$/@<>])", r"\\\1", text)
        result = subprocess.run(
            [executable, "-w", str(binary)],
            input=escaped,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
            env=_process_env(),
        )
        if WORD_RE.search(text) and not UNIT_RE.search(result.stdout):
            raise ValueError("Empty Apertium analysis")
        return parse_stream(result.stdout, text)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ApertiumUnavailableError(f"Apertium:{type(exc).__name__}") from exc


def analyze(text: str) -> list[Token]:
    global _last_error, _last_provider

    if not text.strip():
        return []

    provider = getattr(
        settings,
        "morph_provider",
        "tugantel",
    ).lower()

    # ---------------------------------------------------
    # 1. PRIMARY: Tugan Tel
    # ---------------------------------------------------

    if provider in {
        "tugantel",
        "auto",
    }:
        try:
            units = tugantel.analyze(text)

            tokens = parse_tugantel(
                units,
                text,
            )

            if WORD_RE.search(text) and not tokens:
                raise ValueError(
                    "Empty Tugan Tel analysis"
                )

            _last_error = None
            _last_provider = "tugantel"

            return tokens

        except (
            tugantel.TugantelError,
            ValueError,
            OSError,
        ) as exc:

            # Ничего пользователю не ломаем.
            # Просто идём дальше в Apertium.
            _last_error = (
                f"TuganTel:{type(exc).__name__}"
            )            

    # ---------------------------------------------------
    # 2. FALLBACK: local Apertium
    # ---------------------------------------------------

    try:
        tokens = analyze_apertium(text)
        _last_error = None
        _last_provider = "apertium"
        return tokens
    except ApertiumUnavailableError as exc:
        _last_error = str(exc)

    # ---------------------------------------------------
    # 3. LAST RESORT: fixtures
    # ---------------------------------------------------
    _last_provider = "fixtures"

    return _fixture_analysis(text)


def explain(text: str) -> dict:
    tokens = analyze(text)
    entries = lookup_many((token.lemma, token.pos) for token in tokens if not token.unknown)
    tags = list(dict.fromkeys(tag for token in tokens for tag in token.tags))
    pos_tags = [f"<{token.pos}>" for token in tokens if token.pos]
    rule_tags = list(dict.fromkeys([*tags, *pos_tags]))
    with get_db() as db:
        rules = {row["tag"]: dict(row) for row in db.execute(
            "SELECT * FROM morph_rules WHERE tag IN (SELECT value FROM json_each(?))",
            (json.dumps(rule_tags),),
        )} if rule_tags else {}
    result = []
    for token in tokens:
        item = asdict(token)
        item["lemma_ru"] = entries.get((token.lemma, token.pos), {}).get("translation_ru")
        breakdown = []
        if not token.unknown:
            breakdown.append({
                "part": token.lemma,
                "title": "Лемма",
                "note": item["lemma_ru"] or "",
                "example": "",
                "kind": "lemma",
            })

            # POS is stored separately from morphology tags.  For an
            # uninflected word (for example a postposition such as "турында")
            # there may be no suffix tags at all, which used to leave the learner
            # with only the lemma.  If our rule table has an explanation for the
            # analyzer's POS, show it as a normal learner-facing card.
            if not token.tags and token.pos:
                pos_tag = f"<{token.pos}>"
                pos_rule = rules.get(pos_tag)
                if pos_rule:
                    pos_note = " ".join(filter(None, [
                        pos_rule.get("explanation_ru"),
                        pos_rule.get("harmony_note"),
                    ]))
                    if token.lemma and item["lemma_ru"]:
                        pos_example = f'{token.lemma} — {item["lemma_ru"]}'
                    else:
                        pos_example = " — ".join(filter(None, [
                            pos_rule.get("example_tt"),
                            pos_rule.get("example_ru"),
                        ]))
                    breakdown.append({
                        "part": "",
                        "tag": pos_tag,
                        "title": pos_rule.get("title_ru") or "Часть речи",
                        "note": pos_note,
                        "example": pos_example,
                        "kind": "pos",
                    })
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
                breakdown.append({
                    "part": "",
                    "tag": tag,
                    "title": "Грамматическая характеристика",
                    "note": "Описание этой характеристики пока не добавлено.",
                    "example": "",
                    "kind": "rule",
                    "missing": True,
                })
                continue
            note = " ".join(filter(None, [rule.get("explanation_ru"), rule.get("harmony_note")]))
            allomorphs = (rule.get("allomorphs") or "").strip()
            # Technical/lexical tags such as <tv>, <ant>, <m>, <f> are useful
            # for the analyzer but should not be shown to the learner as if they
            # were visible morphemes.  Show a part only when we actually matched
            # a suffix or the rule describes a visible allomorph.
            visible_part = parts.get(index) or allomorphs

            category = (rule.get("category") or "").casefold()
            lexical_tag = not allomorphs and category in {
                "часть речи",
                "имя собственное",
                "местоимение",
                "синтаксическая функция",
                "служебная метка",
            }
            if lexical_tag and token.lemma and item["lemma_ru"]:
                example = f'{token.lemma} — {item["lemma_ru"]}'
            else:
                example = " — ".join(filter(None, [rule.get("example_tt"), rule.get("example_ru")]))

            breakdown.append({
                "part": visible_part,
                "tag": tag,
                "title": rule.get("title_ru") or "Грамматическая помета",
                "note": note,
                "example": example,
                "kind": "rule",
            })
        item["breakdown"] = breakdown
        result.append(item)
    return {"tokens": result, "mode": status()["mode"]}
