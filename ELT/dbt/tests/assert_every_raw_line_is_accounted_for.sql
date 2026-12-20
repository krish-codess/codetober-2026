-- Row-count reconciliation. Every valid raw line must belong to an item of a capture in
-- int_capture_items (duplicates collapse onto one item, but none may vanish). Returns raw
-- (restaurant, capture) pairs whose line count is not covered.

with raw_captures as (

    select
        restaurant_key,
        captured_at,
        count(*) as raw_lines
    from {{ ref('stg_raw__menu_item_captures') }}
    group by restaurant_key, captured_at

),

modelled as (

    select
        restaurant_key,
        captured_at,
        count(*) as items
    from {{ ref('int_capture_items') }}
    group by restaurant_key, captured_at

)

select
    raw_captures.restaurant_key,
    raw_captures.captured_at,
    raw_captures.raw_lines,
    modelled.items
from raw_captures
left join modelled
    on raw_captures.restaurant_key = modelled.restaurant_key
    and raw_captures.captured_at = modelled.captured_at
where modelled.items is null
    or modelled.items > raw_captures.raw_lines
