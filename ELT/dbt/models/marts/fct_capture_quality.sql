-- What happened to the captures of each month: how many fed the history and how many did not.

select
    restaurants.source_system,
    captures.captured_month,
    count(*) filter (where captures.capture_status = 'applied')::integer as captures_applied,
    count(*) filter (where captures.capture_status = 'partial')::integer as captures_partial,
    count(*) filter (where captures.capture_status = 'superseded')::integer
        as captures_superseded,
    count(*) filter (where captures.is_late and captures.capture_status <> 'partial')::integer
        as captures_late,
    count(distinct captures.restaurant_key)::integer as restaurants_captured
from {{ ref('int_captures') }} as captures
inner join {{ ref('dim_restaurant') }} as restaurants
    on captures.restaurant_key = restaurants.restaurant_key
group by 1, 2
