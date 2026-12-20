# Data profile

What the sources actually look like. The schema, the contract in `mim/contract.py` and the
rules in the dbt project were written after this, not before. Numbers are from the development
warehouse on 2026-10-12.

## Sources

| source | what | lines | restaurants | captures | from | to |
|---|---|---:|---:|---:|---|---|
| `wayback` | Internet Archive captures of fastfoodmenuprices.com chain pages (real) | 59,553 | 15 | 605 | 2013-04-28 | 2026-09-10 |
| `synthetic` | `mim generate`, 6 cities x 30 restaurants (generated, with a truth log) | 404,732 | 180 | 20,269 | 2015-01-01 | 2026-09-29 |
| FRED | 7 BLS CPI series, food away from home | 5,220 observations | | | 1953 | 2026-08 |

## The real captures

Three page layouts over thirteen years, all handled by `mim/parse_html.py`:

- 2013 to mid 2023: one `tablepress` table per page, columns Food / Size / Price, section
  headings as table rows, prices sometimes wrapped in a hidden input.
- 2023 to 2024: several tables under `h3` headings, columns FOOD / PRICE / CAL, plus unrelated
  tables (opening hours) on the same page.
- 2025 on: columns Food / Size / Calories / Price ($), prices without a dollar sign, the item's
  category only in the heading ("Burrito" then a row called "Chicken").

Some bodies arrive still gzip-encoded, and pages declare UTF-8 while containing
cp1252 bytes (the registered-trademark sign in "Big Mac(R)"): 10,557 real lines have a
non-ASCII character in the item name.

By year:

| year | captures | chains | lines | no description | no size |
|---|---:|---:|---:|---:|---:|
| 2013 | 29 | 14 | 2,335 | 100% | 47% |
| 2014 | 51 | 14 | 4,390 | 100% | 44% |
| 2015 | 56 | 14 | 5,246 | 100% | 43% |
| 2016 | 56 | 14 | 5,468 | 100% | 42% |
| 2017 | 46 | 14 | 4,515 | 100% | 45% |
| 2018 | 11 | 6 | 1,372 | 100% | 48% |
| 2019 | 44 | 14 | 4,349 | 100% | 43% |
| 2020 | 44 | 14 | 4,357 | 100% | 44% |
| 2021 | 56 | 14 | 5,237 | 100% | 43% |
| 2022 | 46 | 14 | 4,121 | 100% | 40% |
| 2023 | 48 | 14 | 4,588 | 90% | 45% |
| 2024 | 54 | 14 | 6,096 | 71% | 48% |
| 2025 | 37 | 14 | 4,208 | 71% | 48% |
| 2026 | 27 | 11 | 3,271 | 56% | 60% |

What that means for the design:

- **No descriptions before 2023, and afterwards only a calorie count.** Portion changes in the
  real data can only come from the size column, the item name ("10 pc.") or calories.
  The pipeline found 7 portion decreases in the real data against 851 in the generated menus,
  which print portions. Calorie-based events are labelled as weaker evidence.
- **2018 is nearly empty** (11 captures, 6 chains). Prices are carried forward from the last
  capture, never beyond a chain's final capture.
- **Captures are roughly quarterly**, at irregular dates, so a change is dated to the capture
  that first showed it.
- **The aggregator's prices are stale.** Pages sit unchanged for years and then catch up in one
  capture: the national index moves under 2% between January 2016 and August 2023, and in
  September 2023 Taco Bell's matched items rise 66% at once while 12 of 14 chains do not move. The national index built from this reaches 112.7
  in July 2026 (January 2016 = 100) while the official CPI reaches 153.1. That gap is mostly
  the source's update habits (DECISIONS.md, D16).
- **The 2023 and 2025 redesigns renamed most items.** 477 renames were matched across the real
  data, but 1,509 items are recorded as retired, many of them the same product under a name
  the matcher would not accept. Identity across the redesigns is the weakest part of the real
  series.

Captures per chain: mcdonalds 53, chick-fil-a 47, subway 45, taco-bell 45, kfc 44, popeyes 44,
dominos 43, chipotle 42, pizza-hut 42, sonic 42, five-guys 41, wendys 41, little-caesars 39,
qdoba 36, jimmy-johns 1. Collection stopped part-way through jimmy-johns; 8 of the 23 chains in
`mim/chains.csv` are not collected (the archive index returned 503 for del-taco and
burger-king).

## Rejected at the boundary

Every rejected line is in `raw.quarantine` with its reason and the original text; none is
dropped.

| reason | lines | where from |
|---|---:|---|
| `price_unparseable` | 1,042 | 58 real (such as `0.5`), the rest planted |
| `schema:city:missing` | 222 | planted |
| `schema:item_name:string_pattern_mismatch` | 204 | planted |
| `captured_at_out_of_range` | 201 | planted |
| `price_out_of_range` | 187 | real: `$0.00` placeholders |
| `schema:item_name:string_too_long` | 34 | real |

3 real and 204 generated captures were classed as partial (under half the previous capture's
items) and kept out of the history, so a page that failed to load does not retire a menu.

## The generated menus

The generator exists because no archive has per-city independent restaurants with printed
portions. It writes the same landing format with the same defects the real data has, plus the
ones the real data cannot demonstrate: duplicate lines, missing fields, three price formats,
truncated captures, captures landed months late (held back in `late/`), renames, description
rewrites and portion cuts. Every planted event is in `truth/synthetic_events.jsonl`, which is
what `mim evaluate` scores the matcher and the shrinkflation detector against
(`docs/measurements/matching.md`).

Its price drift is seeded from national CPI, so agreement between a synthetic city and its
official series demonstrates the index machinery and says nothing about that city.

## CPI

Monthly for the US, New York and Chicago; every other month for Houston, San Francisco and
Boston; Los Angeles ends in 2017-12 on FRED. Missing months stay null in the comparison.
History runs back to 1953, with index values well under 100.
