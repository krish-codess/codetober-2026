{{ config(severity='warn') }}

-- Captures that were loaded after their month had been applied to the snapshot. They are in raw
-- but not in the Type 2 history. A warning, not a failure: the published numbers are still
-- correct for what the history contains. The remedy is `mim snapshot --rebuild`.

select *
from {{ ref('int_captures') }}
where is_late and capture_status <> 'partial'
