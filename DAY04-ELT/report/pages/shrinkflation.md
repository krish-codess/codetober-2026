---
title: Shrinkflation
---

A portion cut that raised the price per unit: the stated portion fell by at least 2% and price
divided by portion went up. Portion changes are detected from the item's size, name and
description text, separately from price changes, so an item whose menu price never moved can
still appear here.

```sql sources
select source_system, count(*) as events from warehouse.shrinkflation group by 1 order by 1
```

<Dropdown data={sources} name=source value=source_system title="Data" defaultValue="%">
    <DropdownOption value="%" valueLabel="All sources"/>
</Dropdown>

```sql events
select
    detected_at, restaurant_name, item_name, city, cuisine, source_system, evidence_basis,
    portion_qty_before, portion_qty_after, portion_unit,
    portion_qty_before || ' → ' || portion_qty_after || ' ' || portion_unit as portion_change,
    portion_pct_change / 100 as portion_pct,
    price_cents_before / 100.0 as price_before, price_cents_after / 100.0 as price_after,
    price_pct_change / 100 as price_pct,
    unit_price_pct_change / 100 as unit_price_pct
from warehouse.shrinkflation
where source_system like '${inputs.source.value}'
order by detected_at desc
```

```sql summary
select
    count(*) as events,
    count(*) filter (where price_pct = 0) as with_price_unchanged,
    avg(portion_pct) as avg_portion_cut,
    avg(unit_price_pct) as avg_hidden_rise
from ${events}
```

{#if events.length === 0}

<Alert status="info">
<b>No shrinkflation events in this selection.</b> Either no menu here stated a portion that later
got smaller, or the menus do not print portions at all: without a stated size, weight, count or
calorie figure there is nothing to compare.
</Alert>

{:else}

<BigValue data={summary} value=events title="Events" fmt="#,##0"/>
<BigValue data={summary} value=with_price_unchanged title="...with the menu price unchanged" fmt="#,##0"/>
<BigValue data={summary} value=avg_portion_cut title="Average portion cut" fmt="0.0%"/>
<BigValue data={summary} value=avg_hidden_rise title="Average rise in price per unit" fmt="+0.0%"/>

```sql by_year
select date_trunc('year', detected_at) as year, evidence_basis, count(*) as events
from ${events}
group by all
order by 1
```

<BarChart data={by_year} x=year y=events series=evidence_basis xFmt="yyyy" yAxisTitle="events detected" labels=true/>

"Stated portion" is a weight, volume, count or length printed on the menu. "Calorie count" is
weaker evidence, used where the archive only gives calories: a recipe can be reformulated
without the serving getting smaller.

<DataTable data={events} rows=25 search=true>
    <Column id=detected_at title="First seen" fmt="mmm yyyy"/>
    <Column id=restaurant_name title="Restaurant"/>
    <Column id=item_name title="Item" wrap=true/>
    <Column id=city title="City"/>
    <Column id=portion_change title="Portion"/>
    <Column id=portion_pct title="Portion %" fmt="0.0%"/>
    <Column id=price_before title="Price before" fmt="$0.00"/>
    <Column id=price_after title="Price after" fmt="$0.00"/>
    <Column id=unit_price_pct title="Per-unit %" fmt="+0.0%"/>
    <Column id=evidence_basis title="Evidence"/>
</DataTable>

{/if}
