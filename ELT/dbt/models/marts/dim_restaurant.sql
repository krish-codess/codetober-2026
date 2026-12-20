with capture_items as (

    select * from {{ ref('int_capture_items') }}

),

latest as (

    select distinct on (restaurant_key)
        restaurant_key,
        restaurant_name,
        restaurant_type,
        city,
        cuisine,
        source_system
    from capture_items
    order by restaurant_key, captured_at desc

),

counts as (

    select
        restaurant_key,
        min(captured_at) as first_captured_at,
        max(captured_at) as last_captured_at,
        count(distinct captured_at) filter (where capture_status = 'applied')::integer
            as captures_applied,
        count(distinct captured_at) filter (where capture_status = 'partial')::integer
            as captures_partial,
        count(distinct captured_at) filter (where capture_status = 'superseded')::integer
            as captures_superseded
    from capture_items
    group by restaurant_key

)

select
    latest.restaurant_key,
    latest.restaurant_name,
    latest.restaurant_type,
    latest.city,
    latest.cuisine,
    latest.source_system,
    counts.first_captured_at,
    counts.last_captured_at,
    counts.captures_applied,
    counts.captures_partial,
    counts.captures_superseded
from latest
inner join counts on latest.restaurant_key = counts.restaurant_key
