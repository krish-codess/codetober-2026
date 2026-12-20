---
title: Data quality and method
---

## What was captured, and what was set aside

```sql quality
select
    captured_month, source_system, captures_applied, captures_partial, captures_superseded,
    captures_late, restaurants_captured
from warehouse.capture_quality
order by captured_month
```

```sql totals
select
    source_system,
    sum(captures_applied) as applied,
    sum(captures_partial) as partial,
    sum(captures_superseded) as superseded,
    sum(captures_late) as late,
    min(captured_month) as first_month,
    max(captured_month) as last_month
from ${quality}
group by 1
order by 1
```

<DataTable data={totals} emptySet=pass emptyMessage="No captures have been loaded.">
    <Column id=source_system title="Source"/>
    <Column id=first_month title="From" fmt="mmm yyyy"/>
    <Column id=last_month title="To" fmt="mmm yyyy"/>
    <Column id=applied title="Captures used"/>
    <Column id=partial title="Set aside: cut-off page"/>
    <Column id=superseded title="Replaced by a later capture that month"/>
    <Column id=late title="Arrived late, not yet in history"/>
</DataTable>

<BarChart data={quality} x=captured_month y=captures_applied series=source_system yAxisTitle="captures used per month" emptySet=pass emptyMessage="No captures have been loaded."/>

- **wayback** is real: price pages of national chains from the Internet Archive, a few captures
  a year per chain. Months with no capture carry the last seen price forward.
- **synthetic** is generated, to exercise cities, descriptions and known defects.
- A capture with fewer than half the items of the one before is treated as a page that failed
  to load, not as a menu that lost half its items overnight.
- A capture that arrives after its month was already processed is kept in raw and counted in the
  last column until the history is rebuilt.

## How the index is built

1. **Type 2 history.** Each item has one row per version. A new version starts when the price,
   the description or the listed state changes, dated by the capture that first showed it.
2. **Identity.** An item that disappears while a similar item appears in the same capture
   (similar name, description and price) is the same item renamed. It keeps one id.
3. **Basket.** For each month, the items priced at the end of both that month and the month
   before. New and retired items never enter a month-on-month comparison.
4. **Aggregation.** Geometric mean of price relatives within a restaurant, then across
   restaurants in the city and cuisine (a Jevons index), chained month to month.
5. **Rebasing.** Every series is divided by its own value in the base month and multiplied by
   100. The official CPI is rebased to the same month. Rebasing changes levels, never growth rates.
6. **Per-unit index.** The same computation on price divided by stated portion. It separates
   from the price index exactly when portions change.

## What this does not tell you

- The chain data is a third-party price list, not the chains' own menus, and it is national:
  one price per item, no regional variation.
- Prices are observed only at captures. A change is dated to the capture that showed it; the
  true date is somewhere in the gap before.
- Items are weighted equally within a restaurant and restaurants equally within a city. The CPI
  weights by what people actually spend. The two are comparable in direction, not in level.
- Portions are read from menu text. A portion cut that the menu never printed is invisible.
