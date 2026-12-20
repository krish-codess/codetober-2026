"""Synthetic source with the statistical shape of the Amazon Sports & Outdoors data (see docs/data-profile.md) and
its defects, written as the same raw file shapes so ingestion cannot tell the two apart.

Shape: Zipf item popularity, a heavy-tailed user activity distribution where two thirds of users review once, a four-level
category tree, stores concentrated in a few categories, log-normal prices, ratings skewed to 5, events growing over
time. Signal a model can learn: users have category tastes and tend to stay in the leaf category of their last item.
Defects: blank users, malformed asins, junk ratings, epoch seconds instead of ms, future and garbage timestamps,
exact duplicates, late-arriving batches, items with no metadata, invalid JSON lines, duplicate metadata records,
mixed price formats (69% missing, as in the real catalog), mixed main_category values, and missing titles,
stores, categories and dates.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

TOPS = ["Outdoor Recreation", "Sports & Fitness", "Fan Shop", "Hunting & Fishing", "Cycling", "Water Sports",
        "Team Sports", "Exercise & Fitness"]  # fmt: skip
WORDS = ["pro", "ultra", "lite", "max", "trail", "summit", "storm", "rapid", "classic", "elite", "carbon", "flex",
         "pack", "grip", "dry", "core", "peak", "edge", "terra", "aqua"]  # fmt: skip
NOUNS = ["bottle", "glove", "jacket", "tent", "rod", "reel", "helmet", "mat", "band", "ball", "bag", "lamp", "knife",
         "pump", "net", "sock", "cap", "shoe", "rack", "lock"]  # fmt: skip
START = datetime(2008, 1, 1, tzinfo=UTC).timestamp()
END = datetime(2023, 9, 1, tzinfo=UTC).timestamp()


def _asin(rng: np.random.Generator, n: int) -> np.ndarray:
    alphabet = np.array(list("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"))
    body = rng.integers(0, len(alphabet), size=(n * 2, 9))
    codes = np.unique(np.array(["B" + "".join(alphabet[r]) for r in body]))
    rng.shuffle(codes)
    return codes[:n]


def write_source(raw_dir: Path, n_items: int = 50_000, n_users: int = 60_000, seed: int = 7) -> dict[str, int]:
    rng = np.random.default_rng(seed)
    raw_dir.mkdir(parents=True, exist_ok=True)

    # ---- catalog: top > sub > leaf, 8 x 6 x 5 leaves; items skew to some leaves
    n_leaf = len(TOPS) * 6 * 5
    leaf_top = np.repeat(np.arange(len(TOPS)), 30)
    leaf_of = rng.choice(n_leaf, size=n_items, p=rng.dirichlet(np.full(n_leaf, 0.7)))
    asins = _asin(rng, n_items)
    n_stores = max(10, n_items // 12)
    store_top = rng.integers(0, len(TOPS), n_stores)
    store_w = 1.0 / np.arange(1, n_stores + 1) ** 0.9
    item_store = np.empty(n_items, dtype=np.int64)
    for t in range(len(TOPS)):  # a store sells inside its own top-level category
        members = np.flatnonzero(leaf_top[leaf_of] == t)
        cands = np.flatnonzero(store_top == t)
        cands = cands if len(cands) else np.arange(n_stores)
        w = store_w[cands] / store_w[cands].sum()
        item_store[members] = rng.choice(cands, size=len(members), p=w)
    pop = rng.permutation(1.0 / np.arange(1, n_items + 1) ** 1.05)  # Zipf popularity, unrelated to id order

    # ---- users: heavy-tailed activity, a taste over top-level categories
    activity = np.minimum(rng.geometric(0.66, n_users) + (rng.random(n_users) < 0.03) * rng.zipf(1.8, n_users), 400)
    taste = rng.dirichlet(np.full(len(TOPS), 0.25), n_users)
    leaf_items = [np.flatnonzero(leaf_of == leaf) for leaf in range(n_leaf)]
    leaf_p = [pop[ix] / pop[ix].sum() if len(ix) else ix for ix in leaf_items]
    top_leaves = [np.flatnonzero(leaf_top == t) for t in range(len(TOPS))]
    leaf_mass = np.array([pop[ix].sum() for ix in leaf_items])

    users, items, stamps = [], [], []
    span = END - START
    for u in range(n_users):
        k = int(activity[u])
        # later years are busier: draw the user's first event from a growing density
        t = START + span * rng.random() ** 0.45
        leaf = -1
        for _ in range(k):
            if t > END:
                break
            if leaf >= 0 and rng.random() < 0.45 and len(leaf_items[leaf]):
                pass  # stay in the leaf of the last item: the sequential signal
            else:
                top = rng.choice(len(TOPS), p=taste[u])
                cand = top_leaves[top]
                w = leaf_mass[cand] / leaf_mass[cand].sum()
                leaf = int(rng.choice(cand, p=w))
            if not len(leaf_items[leaf]):
                continue
            users.append(u)
            items.append(int(rng.choice(leaf_items[leaf], p=leaf_p[leaf])))
            stamps.append(t)
            t += rng.exponential(86400 * 60)
    users_a = np.array(users)
    items_a = np.array(items)
    ts_ms = (np.array(stamps) * 1000).astype(np.int64)
    ratings = rng.choice([1, 2, 3, 4, 5], size=len(users_a), p=[0.10, 0.06, 0.08, 0.15, 0.61]).astype(object)
    user_ids = np.array(["A" + format(int(h), "027X")[:27] for h in rng.integers(0, 2**62, n_users)])
    uid = user_ids[users_a].astype(object)
    iid = asins[items_a].astype(object)
    tsv = ts_ms.astype(object)

    # ---- interaction defects
    n = len(uid)

    def pick(frac: float) -> np.ndarray:
        return rng.choice(n, size=max(1, int(n * frac)), replace=False)

    uid[pick(0.002)] = ""
    iid[pick(0.001)] = np.array([a.lower()[:8] for a in iid[pick(0.001)]], dtype=object)
    ratings[pick(0.001)] = rng.choice(["0", "6", "five", ""], size=len(pick(0.001)))
    sec = pick(0.002)
    tsv[sec] = (ts_ms[sec] // 1000).astype(object)
    tsv[pick(0.0005)] = int(datetime(2031, 1, 1, tzinfo=UTC).timestamp() * 1000)
    tsv[pick(0.0005)] = "not-a-time"
    rows = np.stack([uid, iid, ratings.astype(object), tsv], axis=1)
    dups = rows[pick(0.003)]
    rows = np.concatenate([rows, dups])
    order = rng.permutation(len(rows))
    rows = rows[order]
    # Late arrivals: two later batches whose events are scattered back across the whole timeline.
    cut1, cut2 = int(len(rows) * 0.94), int(len(rows) * 0.98)
    batches = {"interactions-0-main.csv.gz": rows[:cut1], "interactions-1-late.csv.gz": rows[cut1:cut2],
               "interactions-2-late.csv.gz": rows[cut2:]}  # fmt: skip
    for name, part in batches.items():
        with gzip.open(raw_dir / name, "wt", encoding="utf-8", newline="\n") as f:
            f.write("user_id,parent_asin,rating,timestamp\n")
            for r in part:
                f.write(",".join(str(x) for x in r) + "\n")

    # ---- metadata with defects
    first_seen = np.full(n_items, END)
    np.minimum.at(first_seen, items_a, np.array(stamps))
    no_meta = rng.random(n_items) < 0.02
    price = np.round(np.exp(rng.normal(3.2, 0.9, n_items)), 2)
    with gzip.open(raw_dir / "meta-0.jsonl.gz", "wt", encoding="utf-8", newline="\n") as f:
        for i in range(n_items):
            if no_meta[i]:
                continue
            leaf = int(leaf_of[i])
            top = int(leaf_top[leaf])
            r = rng.random(8)
            p_kind = r[0]
            p: object = (float(price[i]) if p_kind < 0.30 else None if p_kind < 0.985 else str(price[i])
                         if p_kind < 0.99 else f"${price[i]} - ${round(price[i] * 1.3, 2)}" if p_kind < 0.995 else "—")  # fmt: skip
            avail = datetime.fromtimestamp(first_seen[i] - rng.exponential(86400 * 200), UTC)
            rec = {
                "main_category": "Sports & Outdoors"
                if r[1] < 0.55
                else "AMAZON FASHION"
                if r[1] < 0.71
                else None
                if r[1] < 0.87
                else "Amazon Home",
                "title": None
                if r[2] < 0.003
                else f"{WORDS[(i * 7) % 20].title()} {WORDS[leaf % 20]} {NOUNS[leaf % 20]} {NOUNS[(leaf // 20) % 20]} {i % 97}",
                "average_rating": round(float(rng.uniform(3, 5)), 1),
                "rating_number": int(rng.integers(0, 5000)),
                "price": p,
                "images": [{"large": "x"}] * int(rng.integers(0, 8)),
                "store": None if r[3] < 0.022 else f"Store{int(item_store[i])}",
                "categories": []
                if r[4] < 0.057
                else ["Sports & Outdoors", TOPS[top], f"{TOPS[top]} / sub {leaf // 5 % 6}", f"leaf {leaf}"],
                "details": {}
                if r[5] < 0.3
                else {"Date First Available": avail.strftime("%B %d, %Y").replace(" 0", " ")},
                "parent_asin": str(asins[i]) if r[6] > 0.0005 else str(asins[i]).lower(),
            }
            f.write(json.dumps(rec) + "\n")
            if r[7] < 0.005:  # an older, thinner copy of the same record
                f.write(json.dumps({**rec, "store": None, "categories": [], "title": None}) + "\n")
            if rng.random() < 0.001:
                f.write('{"parent_asin": "' + str(asins[i]) + '", "title": "truncated\n')
    return {"events": len(rows), "items": n_items, "users": n_users}
