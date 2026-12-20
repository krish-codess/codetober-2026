---
title: Cities against CPI
---

Menu inflation in each city next to the official CPI for food away from home in the same metro
area, both rebased to 100 in the same month.

<Alert status="info">
The city restaurants are <b>synthetic</b> (generated, with a known truth log) and their price
drift was seeded from national inflation, so agreement with CPI here shows that the index
machinery works, not a finding about those cities. "United States" is real archived chain data.
</Alert>

```sql city_options
select city, count(*) as months
from warehouse.inflation_vs_cpi
group by city
order by (city = 'United States') desc, city
```

<Dropdown data={city_options} name=city value=city title="City" defaultValue="Chicago"/>

```sql series
select *, menu_yoy_pct / 100 as menu_yoy, cpi_yoy_pct / 100 as cpi_yoy
from warehouse.inflation_vs_cpi
where city = '${inputs.city.value}'
order by price_month
```

```sql coverage
select
    any_value(cpi_frequency) as cpi_frequency,
    any_value(cpi_series_id) as cpi_series_id,
    any_value(base_month) as base_month,
    count(*) as months,
    count(cpi_index) as months_with_cpi,
    max(price_month) filter (where cpi_index is not null) as last_cpi_month,
    max(price_month) as last_menu_month
from ${series}
```

{#if series.length === 0}

<Alert status="negative">
No index has been published for this city.
</Alert>

{:else}

{#if coverage[0].months_with_cpi === 0}

<Alert status="warning">
<b>No official series for {inputs.city.value}.</b> Only the menu index is shown.
</Alert>

{:else if coverage[0].cpi_frequency === 'bimonthly'}

<Alert status="info">
<b>Partial official data.</b> BLS publishes this metro series every other month
(<Value data={coverage} column=months_with_cpi/> of <Value data={coverage} column=months/> months have a value).
The dashed line joins the published months; nothing is interpolated in the table below.
</Alert>

{:else if coverage[0].cpi_frequency === 'discontinued'}

<Alert status="warning">
<b>The official series stops in <Value data={coverage} column=last_cpi_month fmt="mmm yyyy"/>.</b>
FRED carries no later values for this metro area, so the comparison ends there while the menu index continues.
</Alert>

{/if}

<Chart data={series} x=price_month yAxisTitle="index, base month = 100" yMin=90>
    <Line y=menu_price_index name="Menu prices" handleMissing=connect/>
    <Line y=menu_unit_price_index name="Menu prices per unit of portion" handleMissing=connect lineType=dotted lineWidth=3/>
    <Line y=cpi_index name="Official CPI, food away from home" handleMissing=connect lineType=dashed/>
</Chart>

Both series equal 100 in <Value data={coverage} column=base_month fmt="mmm yyyy"/>
(series <Value data={coverage} column=cpi_series_id/>).

### Year over year

<Chart data={series} x=price_month yFmt="0.0%" yAxisTitle="change over 12 months">
    <Line y=menu_yoy name="Menu prices" handleMissing=connect/>
    <Line y=cpi_yoy name="Official CPI" handleMissing=connect lineType=dashed/>
</Chart>

<DataTable data={series} rows=12 sort="price_month desc">
    <Column id=price_month title="Month" fmt="mmm yyyy"/>
    <Column id=menu_price_index title="Menu index" fmt="0.0"/>
    <Column id=menu_unit_price_index title="Per-unit index" fmt="0.0"/>
    <Column id=cpi_index title="CPI index" fmt="0.0"/>
    <Column id=index_gap title="Menu − CPI" fmt="+0.0;-0.0"/>
    <Column id=menu_yoy title="Menu 12-mo" fmt="+0.0%;-0.0%"/>
    <Column id=cpi_yoy title="CPI 12-mo" fmt="+0.0%;-0.0%"/>
    <Column id=restaurant_count title="Restaurants"/>
    <Column id=item_count title="Items in basket"/>
</DataTable>

{/if}

## All cities, latest month with both series

```sql latest
select city, price_month, menu_price_index, cpi_index, index_gap, menu_yoy_pct / 100 as menu_yoy, cpi_yoy_pct / 100 as cpi_yoy
from warehouse.inflation_vs_cpi
where cpi_index is not null
qualify row_number() over (partition by city order by price_month desc) = 1
order by city
```

<DataTable data={latest} emptySet=pass emptyMessage="No city has both a menu index and an official series.">
    <Column id=city title="City"/>
    <Column id=price_month title="Month" fmt="mmm yyyy"/>
    <Column id=menu_price_index title="Menu index" fmt="0.0"/>
    <Column id=cpi_index title="CPI index" fmt="0.0"/>
    <Column id=index_gap title="Menu − CPI" fmt="+0.0;-0.0"/>
    <Column id=menu_yoy title="Menu 12-mo" fmt="+0.0%;-0.0%"/>
    <Column id=cpi_yoy title="CPI 12-mo" fmt="+0.0%;-0.0%"/>
</DataTable>

## By cuisine

```sql cuisine_index
select price_month, cuisine, price_index
from warehouse.price_index
where city = '${inputs.city.value}' and cuisine <> 'all'
order by price_month
```

<LineChart data={cuisine_index} x=price_month y=price_index series=cuisine yAxisTitle="index, base month = 100" yMin=90 labels=false emptySet=pass emptyMessage="No cuisine-level index for this city."/>
