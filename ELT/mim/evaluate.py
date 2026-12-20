"""Score the rename matcher and the shrinkflation detector against the events the generator
planted (truth/synthetic_events.jsonl). Writes docs/measurements/matching.md.

Recall here is a lower bound. The truth log records what a restaurant did; the pipeline can only
see what a capture showed. An item renamed twice between two captures, or renamed and retired
before anyone looked, is counted as a miss although no method could have caught it."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

from mim.config import REPO, settings
from mim.db import connect

THRESHOLDS = (0.3, 0.4, 0.45, 0.5, 0.55, 0.6, 0.7, 0.8)
UNITS = {"oz": "oz", "floz": "oz", "pc": "pieces", "inch": "inch"}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


def _rows(query: str) -> list[tuple[Any, ...]]:
    with connect("transformer") as conn, conn.cursor() as cur:
        cur.execute(query)
        return cur.fetchall()


def evaluate() -> dict[str, Any]:
    truth_path = settings().data_dir / "truth" / "synthetic_events.jsonl"
    # only events the history could contain: up to the last month applied to the snapshot
    horizon = _rows("select to_char(max(partition_month), 'YYYY-MM') from ops.snapshot_partition")
    truth = [
        e
        for e in map(json.loads, truth_path.read_text(encoding="utf-8").splitlines())
        if e["month"] <= horizon[0][0]
    ]

    # --- renames -------------------------------------------------------------------------
    renamed_to: dict[tuple[str, str], str] = {}
    for e in truth:
        if e["event"] == "rename":
            renamed_to[(e["restaurant_key"], _norm(e["item"]))] = _norm(e["new_name"])

    def follows_truth(restaurant: str, old: str, new: str) -> bool:
        """True when the truth log leads from old to new in one or more renames."""
        seen = set()
        while (restaurant, old) in renamed_to and old not in seen:
            seen.add(old)
            old = renamed_to[(restaurant, old)]
            if old == new:
                return True
        return False

    candidates = [
        (r, _norm(a), _norm(b), float(score))
        for r, a, b, score in _rows(
            "select l.restaurant_key, l.from_name, l.to_name, l.match_score"
            " from intermediate.int_item_key_links l"
            " join marts.dim_restaurant d using (restaurant_key)"
            " where d.source_system = 'synthetic'"
        )
    ]
    sweep = []
    for threshold in THRESHOLDS:
        accepted = [c for c in candidates if c[3] >= threshold]
        correct = sum(follows_truth(r, a, b) for r, a, b, _ in accepted)
        sweep.append({
            "threshold": threshold,
            "links": len(accepted),
            "correct": correct,
            "precision": round(correct / len(accepted), 3) if accepted else None,
            "recall": round(correct / len(renamed_to), 3) if renamed_to else None,
        })  # fmt: skip

    # --- shrinkflation -------------------------------------------------------------------
    planted: dict[tuple[str, str, Decimal, Decimal], list[str]] = defaultdict(list)
    for e in truth:
        if e["event"] == "shrink":
            key = (e["restaurant_key"], UNITS[e["unit"]],
                   Decimal(str(e["portion_before"])), Decimal(str(e["portion_after"])))  # fmt: skip
            planted[key].append(e["month"])
    planted_total = sum(len(v) for v in planted.values())
    describing = {r for (r,) in _rows(
        "select distinct restaurant_key from marts.dim_item_history where portion_unit is not null"
    )}  # fmt: skip
    planted_visible = sum(len(v) for k, v in planted.items() if k[0] in describing)

    detected = _rows(
        "select e.restaurant_key, e.portion_unit, e.portion_qty_before, e.portion_qty_after,"
        " to_char(e.detected_month, 'YYYY-MM') from marts.fct_shrinkflation_events e"
        " where e.source_system = 'synthetic' order by e.detected_at"
    )
    hits = 0
    for restaurant, unit, before, after, month in detected:
        months = planted.get((restaurant, unit, before.normalize(), after.normalize()), [])
        earlier = [m for m in months if m <= month]
        if earlier:
            months.remove(earlier[0])
            hits += 1

    result = {
        "renames_planted": len(renamed_to),
        "rename_sweep": sweep,
        "shrink_planted": planted_total,
        "shrink_planted_on_menus_with_portions": planted_visible,
        "shrink_detected": len(detected),
        "shrink_correct": hits,
        "shrink_precision": round(hits / len(detected), 3) if detected else None,
        "shrink_recall": round(hits / planted_total, 3) if planted_total else None,
        "shrink_recall_where_visible": round(hits / planted_visible, 3)
        if planted_visible
        else None,
    }

    lines = [
        "# Matching and detection, scored against planted truth",
        "",
        "Generated by `mim evaluate` from the synthetic dataset; do not edit by hand.",
        "Recall is a lower bound: the truth log records every event, including ones no capture",
        "ever showed (an item renamed twice between captures, a portion cut on a menu that prints",
        "no portions).",
        "",
        f"## Rename matching ({len(renamed_to)} renames planted)",
        "",
        "| threshold | links made | correct | precision | recall |",
        "|---:|---:|---:|---:|---:|",
        *(
            f"| {s['threshold']} | {s['links']} | {s['correct']} | {s['precision']} |"
            f" {s['recall']} |"
            for s in sweep
        ),  # fmt: skip
        "",
        "## Shrinkflation detection",
        "",
        "| | count |",
        "|---|---:|",
        f"| portion cuts planted | {planted_total} |",
        f"| ...of which on menus that state portions | {planted_visible} |",
        f"| events detected | {len(detected)} |",
        f"| detected and planted | {hits} |",
        f"| precision | {result['shrink_precision']} |",
        f"| recall, all planted | {result['shrink_recall']} |",
        f"| recall, where the menu states portions | {result['shrink_recall_where_visible']} |",
        "",
    ]
    out = REPO / "docs" / "measurements" / "matching.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return result
