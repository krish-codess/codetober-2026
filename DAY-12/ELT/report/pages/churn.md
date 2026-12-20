---
title: Menu churn
---

How fast menus turn over, by restaurant type and cuisine. Counted on item identity: an item that
was renamed is neither a retirement nor an addition, which is the difference between this table
and a naive diff of item names.

```sql churn
select
    restaurant_type, cuisine, churn_year, restaurant_count, items_at_start,
    items_added, items_retired, items_returned, items_renamed,
    retire_rate_pct / 100 as retire_rate, add_rate_pct / 100 as add_rate, is_partial_year
from warehouse.menu_churn
where items_at_start > 0
order by churn_year, restaurant_type, cuisine
```

```sql by_type
select
    churn_year,
    restaurant_type,
    sum(items_retired) * 1.0 / sum(items_at_start) as retire_rate,
    sum(items_added) * 1.0 / sum(items_at_start) as add_rate,
    sum(items_renamed) as renamed
from ${churn}
where not is_partial_year
group by all
order by 1, 2
```

{#if churn.length === 0}

<Alert status="info">No churn has been computed yet: it needs at least one January with menus on record.</Alert>

{:else}

## Share of the January menu retired during the year

<LineChart data={by_type} x=churn_year y=retire_rate series=restaurant_type yFmt="0.0%" xFmt="0" markers=true yAxisTitle="retired / items in January"/>

## Items added during the year, relative to the January menu

<LineChart data={by_type} x=churn_year y=add_rate series=restaurant_type yFmt="0.0%" xFmt="0" markers=true yAxisTitle="added / items in January"/>

The current year is left out of the charts because it is not over; it is in the table, flagged.

<DataTable data={churn} rows=20 search=true sort="churn_year desc">
    <Column id=churn_year title="Year" fmt="0"/>
    <Column id=restaurant_type title="Type"/>
    <Column id=cuisine title="Cuisine"/>
    <Column id=restaurant_count title="Restaurants"/>
    <Column id=items_at_start title="Items in January"/>
    <Column id=items_added title="Added"/>
    <Column id=items_retired title="Retired"/>
    <Column id=items_returned title="Returned"/>
    <Column id=items_renamed title="Renamed"/>
    <Column id=retire_rate title="Retire rate" fmt="0.0%"/>
    <Column id=add_rate title="Add rate" fmt="0.0%"/>
    <Column id=is_partial_year title="Year unfinished"/>
</DataTable>

{/if}
