import gzip
import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path

from mim.contract import Rejected, validate_line
from mim.generate import generate


def _run(tmp: Path, **kw) -> dict[str, int]:
    return generate(tmp, seed=4, per_city=3, start=date(2020, 1, 1), end=date(2022, 12, 1), **kw)


def _digest(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*.jsonl.gz")):
        h.update(p.relative_to(root).as_posix().encode() + p.read_bytes())
    return h.hexdigest()


def test_same_seed_same_bytes(tmp_path: Path) -> None:
    _run(tmp_path / "a")
    _run(tmp_path / "b")
    assert _digest(tmp_path / "a") == _digest(tmp_path / "b")


def test_output_has_the_shape_and_the_defects_the_pipeline_must_survive(tmp_path: Path) -> None:
    stats = _run(tmp_path)
    assert stats["restaurants"] == 18 and stats["months"] == 36

    now = datetime(2026, 10, 1, tzinfo=UTC)
    reasons: Counter[str] = Counter()
    captures: Counter[tuple[str, str]] = Counter()
    raw_names: set[str] = set()
    seen: set[str] = set()
    duplicate_lines = 0
    for path in sorted((tmp_path / "landing").rglob("*.jsonl.gz")):
        for line in gzip.decompress(path.read_bytes()).decode().splitlines():
            duplicate_lines += line in seen
            seen.add(line)
            try:
                rec, _ = validate_line(line, now)
            except Rejected as e:
                reasons[e.reason.split(":")[0]] += 1
                continue
            captures[(rec.restaurant_key, rec.captured_at.isoformat())] += 1
            raw_names.add(rec.item_name)

    total = sum(captures.values())
    assert total > 8000
    # the bad lines exist, and are a small minority
    assert reasons["price_unparseable"] > 0 and reasons["schema"] > 0
    assert sum(reasons.values()) < 0.02 * total
    assert duplicate_lines > 0
    # reformatted names (capitals, doubled spaces, trademark sign) are present
    assert any(n.isupper() for n in raw_names) and any("®" in n for n in raw_names)
    # not every restaurant is captured every month
    assert len(captures) < 18 * 36

    events = Counter(
        json.loads(line)["event"]
        for line in (tmp_path / "truth" / "synthetic_events.jsonl").read_text().splitlines()
    )
    assert events["shrink"] > 0 and events["rename"] > 0 and events["retire"] > 0
    # the same bytes delivered twice under another name, for the loader to recognise
    assert list((tmp_path / "landing").rglob("captures-redelivered.jsonl.gz"))
