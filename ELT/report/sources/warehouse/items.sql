select
    i.item_id, i.restaurant_key, i.item_name, i.original_item_name, i.item_label, i.is_active,
    i.current_price_cents / 100.0 as current_price_usd, i.first_seen_at, i.last_changed_at,
    i.version_count, i.rename_count, r.restaurant_name, r.city, r.cuisine, r.source_system,
    r.last_captured_at
from marts.dim_item i
join marts.dim_restaurant r using (restaurant_key)
