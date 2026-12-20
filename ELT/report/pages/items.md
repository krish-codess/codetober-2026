---
title: Item timeline
---

Pick a restaurant and an item. The line is the menu price over time; each mark is a change the
pipeline classified. A renamed item keeps its history: the timeline runs straight through the
rename.

```sql restaurant_options
select
    restaurant_key,
    restaurant_name || ' (' || city || ')' as label,
    source_system
from warehouse.restaurants
order by source_system desc, restaurant_name, city
```

<Dropdown data={restaurant_options} name=restaurant value=restaurant_key label=label title="Restaurant" defaultValue="chipotle"/>

```sql item_options
select
    item_id,
    item_name || coalesce(' → was "' || nullif(original_item_name, item_name) || '"', '')
        || case when is_active then '' else ' (off the menu)' end as label
from warehouse.items
where restaurant_key = '${inputs.restaurant.value}'
order by version_count desc, item_name
```

{#key inputs.restaurant.value}
<Dropdown data={item_options} name=item value=item_id label=label title="Item (most changed first)"/>
{/key}

```sql item
-- the chosen item, or the restaurant's most-changed one while the choice still belongs to the
-- restaurant that was selected before
select *
from warehouse.items
where restaurant_key = '${inputs.restaurant.value}'
order by (item_id = '${inputs.item.value}') desc, version_count desc, item_name
limit 1
```

```sql timeline
-- two points per version (its start and its end) draw the price as steps; a version in which
-- the item was off the menu contributes a gap
select version_no, 0 as is_end, effective_from as ts, case when is_listed and not is_price_outlier then price_usd end as price_usd
from warehouse.item_history
where item_id = (select item_id from ${item})
union all
select version_no, 1 as is_end, effective_until as ts, case when is_listed and not is_price_outlier then price_usd end as price_usd
from warehouse.item_history
where item_id = (select item_id from ${item})
-- a version's end before the next one's start, though both carry the same timestamp
order by version_no, is_end
```

```sql events
select changed_at, price_usd_after, label, change_type, item_name, value_before, value_after, pct_change / 100 as pct_change
from warehouse.item_changes
where item_id = (select item_id from ${item})
order by changed_at
```

```sql marks
select * from ${events} where change_type <> 'item_added'
```

{#if item.length === 0}

<Alert status="info">
Choose an item above to see its history. If the item list is empty, this restaurant has no items in the published data.
</Alert>

{:else}

## {item[0].item_label}

<BigValue data={item} value=current_price_usd title="Latest price" fmt="$0.00"/>
<BigValue data={item} value=version_count title="Versions" fmt="0"/>
<BigValue data={item} value=rename_count title="Renames" fmt="0"/>
<BigValue data={item} value=first_seen_at title="First seen" fmt="mmm yyyy"/>

<LineChart data={timeline} x=ts sort=false y=price_usd yFmt="$0.00" yAxisTitle="menu price" handleMissing=gap markers=false emptySet=pass emptyMessage="No price history for this item.">
    <ReferencePoint data={marks} x=changed_at y=price_usd_after label=label labelPosition=top symbolSize=9/>
</LineChart>

▲ ▼ price up or down · ◆ ◇ portion smaller or larger · ✎ renamed · ¶ description reworded ·
✕ off the menu · ↺ back on the menu. Prices are known only at captures: a change is dated to the
capture that first showed it, and the line ends at the restaurant's last capture.

### Every change, as a table

<DataTable data={events} rows=20 emptySet=pass emptyMessage="This item has not changed since it was first seen.">
    <Column id=changed_at title="First seen on" fmt="mmm d, yyyy"/>
    <Column id=label title="Change"/>
    <Column id=value_before title="Before" wrap=true/>
    <Column id=value_after title="After" wrap=true/>
    <Column id=pct_change title="%" fmt="+0.0%;-0.0%"/>
</DataTable>

{/if}
