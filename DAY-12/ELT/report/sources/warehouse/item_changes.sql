select
    c.change_id, c.item_id, c.restaurant_key, c.changed_at, c.changed_month, c.change_type,
    c.item_name, c.value_before, c.value_after, c.pct_change,
    c.price_cents_after / 100.0 as price_usd_after,
    -- a symbol and words for every kind of change: the chart never relies on colour alone
    case c.change_type
        when 'price_increase' then '▲ +' || c.pct_change || '%'
        when 'price_decrease' then '▼ ' || c.pct_change || '%'
        when 'portion_decrease' then '◆ portion ' || c.pct_change || '%'
        when 'portion_increase' then '◇ portion +' || c.pct_change || '%'
        when 'item_renamed' then '✎ renamed'
        when 'item_retired' then '✕ off the menu'
        when 'item_returned' then '↺ back on the menu'
        when 'description_rewrite' then '¶ reworded'
        when 'item_added' then '● first seen'
    end as label,
    r.city, r.cuisine, r.restaurant_type, r.source_system
from marts.fct_item_changes c
join marts.dim_restaurant r using (restaurant_key)
