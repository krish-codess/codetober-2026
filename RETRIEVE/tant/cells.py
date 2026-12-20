"""Cell-level parsing: what a published cell says, separated into value, unit, and footnote.

A cell is never rescaled here. "1,234" under "(in millions of dollars)" stays 1234; the scale is metadata.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

# Codes statistical publications print instead of a number. Seen in the real inputs: ".........." (OMB),
# "(X)" not applicable (Census), "—" and "N/A" (Wikipedia). Matched case-insensitively after stripping.
NULL_TOKENS = frozenset(
    {"", "-", "--", "–", "—", "−", "n/a", "na", "n.a.", "(na)", "(x)", "(d)", "(s)", "(z)", "?", "tba", "tbd", "nan"}
    | {"null", "*"}
)
_DOTS = re.compile(r"^[.…·]{2,}$")
_SPACES = re.compile(r"[\s   ]+")
_CITATION = re.compile(r"\s*\[(?:\d{1,3}|[a-z]|note \d+|citation needed)\]", re.IGNORECASE)
_FOOTNOTE_PAREN = re.compile(r"\s*\((\d{1,2}|[a-z]|[rpe])\)$")  # "2024 (42)", "1,204 (r)"
_FOOTNOTE_MARK = re.compile(r"\s*([*†‡§]+)$")
_NUMBER = re.compile(
    r"^(?P<open>\()?\s*(?P<cur1>US\$|\$|€|£|¥|USD\s)?\s*(?P<sign>[-+])?\s*(?P<cur2>\$|€|£|¥)?\s*"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)"
    r"\s*(?P<suffix>%|[A-Za-z]{1,6}\.?|[A-Za-z]{1,6}²)?\s*(?P<close>\))?$"
)
_ORDINAL = {"st", "nd", "rd", "th"}
_CURRENCY = {"$": "USD", "US$": "USD", "USD": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}
_DATE_FORMATS = ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%m/%d/%Y", "%b. %d, %Y")


@dataclass(frozen=True)
class Parsed:
    kind: str  # null | int | float | date | text
    value: Any
    unit: str | None = None
    note: str | None = None
    null_code: str | None = None


def clean_text(raw: str) -> str:
    return _SPACES.sub(" ", raw.replace("−", "-")).strip()


def split_note(text: str) -> tuple[str, str | None]:
    """Strip footnote and citation markers from the end of a cell, returning (text, marker)."""
    note = None
    text = _CITATION.sub("", text).strip()
    m = _FOOTNOTE_PAREN.search(text) or _FOOTNOTE_MARK.search(text)
    if m and m.start() > 0:
        note, text = m.group(1), text[: m.start()].strip()
    return text, note


def is_null_token(text: str) -> bool:
    return text.lower() in NULL_TOKENS or bool(_DOTS.match(text))


def parse_number(text: str) -> tuple[int | float, str | None] | None:
    m = _NUMBER.match(text)
    if not m or bool(m.group("open")) != bool(m.group("close")):
        return None
    digits = m.group("num").replace(",", "")
    value: int | float = float(digits) if "." in digits else int(digits)
    if m.group("open") or m.group("sign") == "-":  # "(1,234)" is accounting notation for -1234
        value = -value
    cur = (m.group("cur1") or m.group("cur2") or "").strip()
    suffix = m.group("suffix")
    if suffix and cur:
        return None  # "$5 m": currency plus a suffix is ambiguous about magnitude; leave it as text
    if suffix and suffix.lower() in _ORDINAL:
        return value, None  # "1st", "22nd": an ordinal is a plain integer
    unit = _CURRENCY.get(cur) if cur else ("percent" if suffix == "%" else suffix)
    return value, unit


def parse_date(text: str) -> dt.date | None:
    if not (6 <= len(text) <= 20) or not any(ch.isdigit() for ch in text):
        return None
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_cell(raw: Any) -> Parsed:
    if raw is None:
        return Parsed("null", None)
    if isinstance(raw, bool):
        return Parsed("text", str(raw))
    if isinstance(raw, int):
        return Parsed("int", raw)
    if isinstance(raw, float):
        if raw != raw:  # NaN
            return Parsed("null", None)
        return Parsed("int", int(raw)) if raw.is_integer() and abs(raw) < 2**53 else Parsed("float", raw)
    if isinstance(raw, dt.datetime):
        return Parsed("date", raw.date())
    if isinstance(raw, dt.date):
        return Parsed("date", raw)
    text, note = split_note(clean_text(str(raw)))
    if is_null_token(text):
        return Parsed("null", None, note=note, null_code=text or None)
    num = parse_number(text)
    if num is not None:
        value, unit = num
        return Parsed("float" if isinstance(value, float) else "int", value, unit, note)
    day = parse_date(text)
    if day is not None:
        return Parsed("date", day, note=note)
    return Parsed("text", text, note=note)


def is_year(p: Parsed) -> bool:
    return p.kind == "int" and p.unit is None and 1800 <= p.value <= 2100


def display(raw: Any) -> str:
    """How a raw cell is shown to a person: as published, whitespace normalised."""
    if raw is None:
        return ""
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw))
    if isinstance(raw, dt.datetime):
        return raw.date().isoformat()
    return clean_text(str(raw))
