"""The boundary: one landed line is one observed menu line, as text. Everything that enters the
warehouse passes `validate_line`; what fails is quarantined with a reason, never dropped."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, ValidationError

MIN_CAPTURED_AT = datetime(2005, 1, 1, tzinfo=UTC)
MAX_PRICE_CENTS = 50_000

Key = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,119}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"\S")]


class MenuLine(BaseModel):
    """Schema of a line in landing/menus/**/*.jsonl.gz. Both the Wayback collector and the
    generator write exactly this."""

    model_config = ConfigDict(extra="forbid")

    source_system: Literal["synthetic", "wayback"]
    restaurant_key: Key
    restaurant_name: Label
    restaurant_type: Literal["chain", "independent"]
    city: Label
    cuisine: Label
    captured_at: AwareDatetime
    source_url: Annotated[str, StringConstraints(max_length=500)] | None = None
    section: Annotated[str, StringConstraints(max_length=200)] | None = None
    item_name: Annotated[str, StringConstraints(min_length=1, max_length=300, pattern=r"\S")]
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    size: Annotated[str, StringConstraints(max_length=100)] | None = None
    price_text: Annotated[str, StringConstraints(max_length=40)]


class Rejected(Exception):
    """reason is a short stable code, safe to group by in raw.quarantine."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_PRICE = re.compile(r"^\s*(?:USD|\$)?\s*(\d{1,3})(?:[.,](\d{2}))?\s*\+?\s*$", re.IGNORECASE)


def parse_price_cents(text: str) -> int:
    """'$8.95', '8.95', '8,95', 'USD 8.95', '$8.95+' and '9' are prices. Ranges, 'Market Price'
    and anything else are not: guessing a number out of them would invent data."""
    m = _PRICE.match(text)
    if not m:
        raise Rejected("price_unparseable")
    cents = int(m.group(1)) * 100 + int(m.group(2) or 0)
    if not 0 < cents <= MAX_PRICE_CENTS:
        raise Rejected("price_out_of_range")
    return cents


def validate_line(line: str, now: datetime) -> tuple[MenuLine, int]:
    """Returns the record and its price in cents, or raises Rejected."""
    try:
        payload = json.loads(line)
    except ValueError:
        raise Rejected("invalid_json") from None
    try:
        rec = MenuLine.model_validate(payload)
    except ValidationError as e:
        first = e.errors()[0]
        field = ".".join(str(p) for p in first["loc"]) or "record"
        raise Rejected(f"schema:{field}:{first['type']}") from None
    if not MIN_CAPTURED_AT <= rec.captured_at <= now + timedelta(days=1):
        raise Rejected("captured_at_out_of_range")
    return rec, parse_price_cents(rec.price_text)
