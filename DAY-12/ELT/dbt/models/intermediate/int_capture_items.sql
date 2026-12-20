{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='restaurant_key',
    indexes=[
        {'columns': ['restaurant_key', 'captured_at']},
        {'columns': ['captured_month']},
    ],
) }}

-- One row per distinct item in each capture of a restaurant's menu, with a verdict on the capture.
--
-- Incremental, and late data is expected: a restaurant is recomputed in full whenever any line of
-- it has been loaded since the last run, because a late capture changes which neighbour each
-- capture is compared with. Restaurants with nothing new are not touched.

with lines as (

    select * from {{ ref('stg_raw__menu_item_captures') }}
    {% if is_incremental() %}
    where restaurant_key in (
        select restaurant_key
        from {{ ref('stg_raw__menu_item_captures') }}
        where loaded_at > (select coalesce(max(loaded_at), '-infinity') from {{ this }})
    )
    {% endif %}

),

sectioned as (

    -- "Chicken" under Burrito and "Chicken" under Tacos are different items; the same name in one
    -- section twice is a duplicated line.
    select
        *,
        min(coalesce(section_norm, '')) over same_name
            <> max(coalesce(section_norm, '')) over same_name as in_several_sections
    from lines
    window same_name as (
        partition by restaurant_key, captured_at, item_name_norm, coalesce(size_norm, '')
    )

),

keyed as (

    select
        *,
        concat_ws(
            ' | ',
            case
                when in_several_sections and section_norm is not null
                    then section_norm || ' ' || item_name_norm
                else item_name_norm
            end,
            size_norm
        ) as item_key
    from sectioned

),

deduplicated as (

    select
        *,
        row_number() over (
            partition by restaurant_key, captured_at, item_key
            order by line_no, file_sha256
        ) as copy_no
    from keyed

),

items as (

    select * from deduplicated where copy_no = 1

),

captures as (

    select
        restaurant_key,
        captured_at,
        count(*) as capture_item_count,
        count(*) < {{ var('partial_capture_ratio') }} * lag(count(*)) over (
            partition by restaurant_key order by captured_at
        ) as is_partial
    from items
    group by restaurant_key, captured_at

),

ranked as (

    -- the snapshot has monthly resolution: of several good captures in a month, the last one wins
    select
        *,
        row_number() over (
            partition by restaurant_key, {{ utc_month('captured_at') }}, coalesce(is_partial, false)
            order by captured_at desc
        ) as recency_in_month
    from captures

)

select
    md5(items.restaurant_key || '|' || items.item_key) as item_key_id,
    items.restaurant_key,
    items.captured_at,
    items.captured_month,
    items.item_key,
    items.source_system,
    items.restaurant_name,
    items.restaurant_type,
    items.city,
    items.cuisine,
    items.source_url,
    items.section_raw,
    items.item_name_raw,
    items.description_raw,
    items.size_raw,
    items.description_norm,
    items.price_cents,
    items.loaded_at,
    ranked.capture_item_count::integer as capture_item_count,
    case
        when coalesce(ranked.is_partial, false) then 'partial'
        when ranked.recency_in_month = 1 then 'applied'
        else 'superseded'
    end as capture_status
from items
inner join ranked
    on items.restaurant_key = ranked.restaurant_key
    and items.captured_at = ranked.captured_at
