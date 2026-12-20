-- One row per item: who it is now, and how much history it has.

with versions as (

    select * from {{ ref('int_item_versions') }}

),

current_version as (

    select * from versions where is_current

),

history as (

    select
        item_id,
        min(valid_from) as first_seen_at,
        max(valid_from) as last_changed_at,
        count(*)::integer as version_count,
        (count(distinct item_key_id) - 1)::integer as rename_count,
        min(item_name) filter (where version_no = 1) as original_item_name
    from versions
    group by item_id

)

select
    current_version.item_id,
    current_version.restaurant_key,
    current_version.item_name,
    history.original_item_name,
    -- what the report's item picker shows
    restaurants.restaurant_name || ' · ' || current_version.item_name
        || coalesce(' (' || current_version.size || ')', '') as item_label,
    current_version.is_listed as is_active,
    current_version.price_cents as current_price_cents,
    current_version.portion_qty as current_portion_qty,
    current_version.portion_unit as current_portion_unit,
    history.first_seen_at,
    history.last_changed_at,
    history.version_count,
    history.rename_count
from current_version
inner join history on current_version.item_id = history.item_id
inner join {{ ref('dim_restaurant') }} as restaurants
    on current_version.restaurant_key = restaurants.restaurant_key
