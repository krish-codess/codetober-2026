{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['item_id', 'price_month'],
    indexes=[{'columns': ['item_id', 'price_month'], 'unique': true}],
) }}

-- The price panel the index is computed on: one row per item and month, holding the price in
-- effect at the end of that month. A price is carried forward from the capture that set it until
-- the restaurant's last capture, never beyond: no observation, no price.
--
-- Incremental. Type 2 history only grows at its recent end, so a normal run re-derives the last
-- `lookback_months` months and leaves older months alone. After `mim snapshot --rebuild` (the
-- remedy for late-arriving captures) the model is rebuilt with --full-refresh.

with versions as (

    select * from {{ ref('int_item_versions') }}
    where is_listed and not is_price_outlier

),

last_capture as (

    select
        restaurant_key,
        max(captured_month) as last_month
    from {{ ref('int_capture_items') }}
    where capture_status = 'applied'
        and captured_month <= (select max(partition_month) from {{ source('ops', 'snapshot_partition') }})
    group by restaurant_key

),

spans as (

    select
        versions.*,
        {{ utc_month('versions.valid_from') }} as first_month,
        case
            when versions.valid_to is null then last_capture.last_month
            -- the last month whose end this version was still in effect at
            else date_trunc('month', (versions.valid_to at time zone 'UTC') - interval '1 month')::date
        end as last_month
    from versions
    inner join last_capture on versions.restaurant_key = last_capture.restaurant_key

)

select
    spans.item_id,
    months.price_month::date as price_month,
    spans.restaurant_key,
    spans.price_cents,
    spans.portion_qty,
    spans.portion_unit
from spans
cross join lateral generate_series(
    spans.first_month::timestamp, spans.last_month::timestamp, interval '1 month'
) as months (price_month)
{% if is_incremental() %}
where months.price_month >= (
    select max(price_month) - interval '{{ var("lookback_months") }} months' from {{ this }}
)
{% endif %}
