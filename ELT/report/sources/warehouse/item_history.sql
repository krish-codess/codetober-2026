select
    h.item_version_id, h.item_id, h.version_no, h.effective_from,
    -- the current version runs to the restaurant's last capture: nothing is known after it
    coalesce(h.effective_to, r.last_captured_at) as effective_until,
    h.is_current, h.is_listed, h.item_name, h.description, h.size, h.price_usd,
    h.portion_qty, h.portion_unit, h.unit_price_cents, h.is_price_outlier
from marts.dim_item_history h
join marts.dim_restaurant r using (restaurant_key)
