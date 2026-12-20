-- The Type 2 dimension: one row per version of each item, effective_from inclusive and
-- effective_to exclusive (null for the current version).

select
    item_version_id,
    item_id,
    restaurant_key,
    version_no,
    valid_from as effective_from,
    valid_to as effective_to,
    is_current,
    is_listed,
    item_name,
    section,
    size,
    description,
    price_cents,
    round(price_cents / 100.0, 2) as price_usd,
    portion_qty,
    portion_unit,
    round(price_cents / portion_qty, 2) as unit_price_cents,
    is_price_outlier
from {{ ref('int_item_versions') }}
