---
title: Menu Inflation Machine
---

What restaurants charged for the same item, month by month, and where the portion quietly got
smaller. Every number on this site comes from menu captures turned into a Type 2 history; each
item keeps one identity across renames, so the index follows the same basket over time.

```sql build
select
    built_at,
    latest_capture_at,
    latest_index_month,
    latest_cpi_month
from warehouse.build_info
```

{#if build.length === 0}

<Alert status="negative">
<b>No data.</b> The warehouse has not published any marts yet. Run <code>mim run</code>, then rebuild this site.
</Alert>

{:else}

<!-- Evaluated in the reader's browser, so a site nobody has rebuilt says so by itself. -->
{#if (Date.now() - new Date(build[0].built_at).getTime()) / 86400000 > 45}

<Alert status="warning">
<b>These numbers are {Math.floor((Date.now() - new Date(build[0].built_at).getTime()) / 86400000)} days old.</b> The pipeline has not published since <Value data={build} column=built_at fmt="mmm d, yyyy"/>; newer menu captures and CPI releases are not included.
</Alert>

{/if}

<p class="text-sm">
Built <Value data={build} column=built_at fmt="mmm d, yyyy"/> ·
menus through <Value data={build} column=latest_capture_at fmt="mmm yyyy"/> ·
official CPI through <Value data={build} column=latest_cpi_month fmt="mmm yyyy"/>
</p>

{/if}

## National chains against the official CPI

Real data: archived price lists of <Value data={chains} column=restaurants/> national chains,
compared with the BLS index for food away from home.
{#if headline_latest.length > 0}
Both lines equal 100 in <Value data={headline_latest} column=base_month fmt="mmm yyyy"/>.
{/if}

```sql chains
select count(*) as restaurants from warehouse.restaurants where source_system = 'wayback'
```

```sql headline
select price_month, menu_price_index, menu_unit_price_index, cpi_index
from warehouse.inflation_vs_cpi
where city = 'United States'
order by price_month
```

```sql headline_latest
select
    base_month,
    price_month,
    menu_price_index,
    cpi_index,
    index_gap,
    menu_yoy_pct / 100 as menu_yoy,
    cpi_yoy_pct / 100 as cpi_yoy
from warehouse.inflation_vs_cpi
where city = 'United States' and cpi_index is not null
order by price_month desc
limit 1
```

<BigValue data={headline_latest} value=menu_price_index title="Menu price index" fmt="0.0" emptySet=pass emptyMessage="No chain data"/>
<BigValue data={headline_latest} value=cpi_index title="Official CPI, same base" fmt="0.0" emptySet=pass emptyMessage="No CPI data"/>
<BigValue data={headline_latest} value=index_gap title="Menu minus CPI (index points)" fmt="+0.0;-0.0" emptySet=pass emptyMessage="n/a"/>
<BigValue data={headline_latest} value=menu_yoy title="Menu prices, 12 months" fmt="+0.0%;-0.0%" emptySet=pass emptyMessage="n/a"/>

<Chart data={headline} x=price_month yAxisTitle="index, base month = 100" yMin=80 emptySet=pass emptyMessage="No national chain data has been published yet.">
    <Line y=menu_price_index name="Menu prices" handleMissing=connect/>
    <Line y=menu_unit_price_index name="Menu prices per unit of portion" handleMissing=connect lineType=dotted lineWidth=3/>
    <Line y=cpi_index name="Official CPI, food away from home" handleMissing=connect lineType=dashed/>
</Chart>

Solid: menu prices. Dotted: the same prices per unit of stated portion (it pulls away from the
solid line when portions shrink). Dashed: official CPI. The menu lines move in steps because the
archive captured these pages a few times a year, and a price change is dated to the capture that
first showed it.

## Where to look next

- [Item timeline](/items): one item's price over the years, with every change marked.
- [Cities against CPI](/cities): menu inflation by city next to the official series for that city.
- [Shrinkflation](/shrinkflation): portion cuts that raised the price per unit.
- [Menu churn](/churn): how fast menus turn over, by restaurant type.
- [Data quality and method](/method): what was captured, what was set aside, how the index is built.

```sql counts
select
    (select count(*) from warehouse.restaurants) as restaurants,
    (select count(*) from warehouse.items) as items,
    (select count(*) from warehouse.item_history) as versions,
    (select count(*) from warehouse.item_changes where change_type = 'item_renamed') as renames,
    (select count(*) from warehouse.shrinkflation) as shrinkflation_events
```

<BigValue data={counts} value=restaurants title="Restaurants" fmt="#,##0"/>
<BigValue data={counts} value=items title="Items tracked" fmt="#,##0"/>
<BigValue data={counts} value=versions title="Item versions (Type 2 rows)" fmt="#,##0"/>
<BigValue data={counts} value=renames title="Renames matched" fmt="#,##0"/>
<BigValue data={counts} value=shrinkflation_events title="Shrinkflation events" fmt="#,##0"/>
