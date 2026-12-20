{{ config(materialized='view') }}

-- One row per capture of a restaurant's menu, with what the pipeline did with it.

select
    capture_items.restaurant_key,
    capture_items.captured_at,
    capture_items.captured_month,
    capture_items.capture_status,
    max(capture_items.capture_item_count) as item_count,
    max(capture_items.loaded_at) as loaded_at,
    -- Late: its month is at or behind the snapshot's high-water mark, and either the month was
    -- applied before this capture was loaded or the month was never applied at all. The Type 2
    -- history does not contain it until `mim snapshot --rebuild`.
    coalesce(
        capture_items.captured_month <= (
            select max(partition_month) from {{ source('ops', 'snapshot_partition') }}
        ) and coalesce(max(capture_items.loaded_at) > max(applied.applied_at), true),
        false
    ) as is_late
from {{ ref('int_capture_items') }} as capture_items
left join {{ source('ops', 'snapshot_partition') }} as applied
    on capture_items.captured_month = applied.partition_month
group by 1, 2, 3, 4
