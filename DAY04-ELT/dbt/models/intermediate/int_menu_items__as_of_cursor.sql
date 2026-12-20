{{ config(materialized='view') }}

-- "The menus as they stand" for the month in ops.snapshot_cursor: what snap_menu_items compares
-- against its history. `mim snapshot` moves the cursor forward one month at a time and runs
-- `dbt snapshot` after each move; that is how captures from 2013 become Type 2 history in 2026.
--
-- Only restaurants captured in the cursor month appear, so a month with no capture leaves a
-- restaurant's history alone. For those that do appear: listed items as captured, and items that
-- were on the previous capture but are missing from this one as a row with is_listed = false that
-- repeats their last known attributes. Retirement is therefore an ordinary tracked change and
-- needs no hard-delete handling.
--
-- int_capture_items is referenced directly each time, not through a CTE: a CTE used three times
-- is materialised in full, and this view runs once per replayed month. Each reference below is an
-- index lookup (measurements/explain_as_of_cursor.txt).

with captures as (

    select distinct
        items.restaurant_key,
        items.captured_at
    from {{ ref('int_capture_items') }} as items
    where items.capture_status = 'applied'
        and items.captured_month = (select as_of_month from {{ source('ops', 'snapshot_cursor') }})

),

previous_captures as (

    select
        captures.restaurant_key,
        captures.captured_at,
        (
            select max(earlier.captured_at)
            from {{ ref('int_capture_items') }} as earlier
            where earlier.restaurant_key = captures.restaurant_key
                and earlier.captured_at < captures.captured_at
                and earlier.capture_status = 'applied'
        ) as previous_captured_at
    from captures

),

listed as (

    select items.*
    from {{ ref('int_capture_items') }} as items
    inner join captures
        on items.restaurant_key = captures.restaurant_key
        and items.captured_at = captures.captured_at

),

went_missing as (

    -- Items of the restaurant's previous applied capture: the only ones that can have just
    -- disappeared. An item already missing last time is not repeated; the snapshot leaves keys
    -- that are absent from its source untouched, so it simply stays unlisted.
    select
        items.*,
        previous_captures.captured_at as missing_at
    from {{ ref('int_capture_items') }} as items
    inner join previous_captures
        on items.restaurant_key = previous_captures.restaurant_key
        and items.captured_at = previous_captures.previous_captured_at
    where not exists (
        select 1 from listed where listed.item_key_id = items.item_key_id
    )

)

select
    item_key_id, restaurant_key, item_key, source_system, section_raw, item_name_raw,
    description_raw, size_raw, description_norm, price_cents,
    true as is_listed,
    captured_at
from listed

union all

select
    item_key_id, restaurant_key, item_key, source_system, section_raw, item_name_raw,
    description_raw, size_raw, description_norm, price_cents,
    false as is_listed,
    missing_at as captured_at
from went_missing
