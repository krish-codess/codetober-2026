-- One row describing this build, so the report can say how old its numbers are.

select
    now() as built_at,
    (select max(loaded_at) from {{ ref('stg_raw__menu_item_captures') }}) as raw_loaded_through,
    (select max(last_captured_at) from {{ ref('dim_restaurant') }}) as latest_capture_at,
    (select max(price_month) from {{ ref('fct_price_index') }}) as latest_index_month,
    (select max(obs_month) from {{ ref('stg_raw__cpi_observations') }}) as latest_cpi_month,
    {{ index_base_month() }} as index_base_month
