from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any

import httpx

from app.config import settings

class TugantelError(RuntimeError):    
    pass

@dataclass
class Reading:
    lemma: str
    pos: str
    tags: list[str]

@dataclass
class Unit:
    surface: str
    readings: list[Reading]

POS_MAP = {
    "N": "n",
    "ADJ": "adj",
    "V": "v",
    "ADV": "adv",
    "NUM": "num",
    "PN": "prn",
    "CNJ": "cnjcoo",
    "POST": "post",
    "PART": "part",
    "INTRJ": "ij",

    "MOD": "mod",
    "IMIT": "imit",
}

TAG_MAP = {
    "SG": "<sg>",
    "PL": "<pl>",

    "POSS_1SG": "<px1sg>",
    "POSS_2SG": "<px2sg>",
    "POSS_3": "<px3sp>",
    "POSS_3SG": "<px3sp>",
    "POSS_1PL": "<px1pl>",
    "POSS_2PL": "<px2pl>",
    "POSS_3PL": "<px3sp>",

    "NOM": "<nom>",
    "GEN": "<gen>",
    
    "DIR": "<dat>",

    "ACC": "<acc>",
    "ABL": "<abl>",
    "LOC": "<loc>",

    "PRES": "<pres>",
    "PST_DEF": "<past>",
    "PST_INDF": "<gpr_past>",

    "FUT_DEF": "<fut>",
    "FUT_INDF": "<aor>",

    "NEG": "<neg>",

    "INF_1": "<inf>",
    "VN_1": "<ger>",
}

TAG_NAME_RE = re.compile(r"^([^()]+)")

def normalize_tag(raw: str) -> str:
    match = TAG_NAME_RE.match(raw.strip())

    if not match:
        return ""

    name = match.group(1).upper()

    if name.startswith("IMP_") or name.startswith("PREC_"):
        return "<imp>"

    if name in {"1SG", "1PL"}:
        return "<p1>"

    if name in {"2SG", "2PL"}:
        return "<p2>"

    if name in {"3SG", "3PL"}:
        return "<p3>"

    if name in TAG_MAP:
        return TAG_MAP[name]

    return f"<{name.lower()}>"

def _parse_reading(value:str) -> Reading | None:

    parts = [
        part.strip()
        for part in value.split("+")
        if part.strip()
    ]

    if len(parts) < 2:
        return None

    lemma = parts[0]
    raw_pos = parts[1].upper()

    pos = POS_MAP.get(raw_pos)

    if not lemma or not pos:
        return None

    tags = [
        tag
        for tag in (
            normalize_tag(part)
            for part in parts[2:]
        )
        if tag
    ]

    return Reading(
        lemma=lemma,
        pos=pos,
        tags=tags,
    )

def parse_payload(payload: Any) -> list[Unit]:

    if not isinstance(payload, Mapping):
        raise TugantelError(
            f"Tugan Tel returned unexpected payload type: {type(payload).__name__}"
        )

    analyzed = payload.get("analyzed")

    if not isinstance(analyzed, str):
        raise TugantelError(
            "Tugan Tel response has no string field 'analyzed'"
        )

    lines = [
        line.strip()
        for line in analyzed.splitlines()
        if line.strip()
    ]

    units: list[Unit] = []

    index = 0

    while index < len(lines):
        surface = lines[index]

        if surface.lower().startswith("type"):
            index += 1
            continue

        if index + 1 >= len(lines):
            break

        analysis_line = lines[index + 1]

        if "+" not in analysis_line or ";" not in analysis_line:
            index += 1
            continue

        readings: list[Reading] = []

        for value in analysis_line.split(";"):
            value = value.strip()

            if not value:
                continue

            reading = _parse_reading(value)

            if reading is not None:
                readings.append(reading)

        if readings:
            units.append(
                Unit(
                    surface=surface,
                    readings=readings,
                )
            )

            index += 2
        else:
            index += 1

    return units

def analyze_raw(text: str) -> Any:
    """Send text to Tugan Tel and return the raw decoded JSON response"""

    if not text.strip():
        return {
            "source": text,
            "analyzed": "",
        }

    try:
        with httpx.Client(
            timeout=settings.tugantel_morph_timeout,
            follow_redirects=True,
        ) as client:
            
            response = client.post(
                settings.tugantel_morph_url,
                data={"text": text},
                headers={
                    "Accept": "application/json",
                    "User-Agent": "BUKITAP/1.0"
                },
            )

            response.raise_for_status()

    except httpx.HTTPError as exc:
        raise TugantelError(
            f"Tugan Tel request failed: {exc}"
        ) from exc

    try:
        return response.json()

    except ValueError as exc:
        raise TugantelError(
            "Tugan Tel returned invalid JSON"
        ) from exc

def analyze(text: str) -> list[Unit]:
    return parse_payload(analyze_raw(text))
    