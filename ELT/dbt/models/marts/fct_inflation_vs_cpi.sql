-- City menu index next to the official CPI "Food away from home" for the same city.
--
-- Both series are rebased here to one common month, the first month at or after
-- MIM_INDEX_BASE_MONTH in which the city has both a menu index and a CPI value, so they start
-- from the same 100. cpi_index is null in months BLS did not publish (bimonthly metro series,
-- the October 2025 gap, a discontinued series): missing official data is shown as missing, never
-- interpolated.

with menu as (

    select * from {{ ref('fct_price_index') }} where cuisine = 'all'

),

cpi as (

    select
        series.city,
        series.series_id,
        series.frequency,
        observations.obs_month,
        observations.cpi_value
    from {{ ref('stg_raw__cpi_observations') }} as observations
    inner join {{ ref('cpi_series') }} as series
        on observations.series_id = series.series_id

),

joined as (

    select
        menu.city,
        menu.price_month,
        menu.price_index,
        menu.unit_price_index,
        menu.restaurant_count,
        menu.item_count,
        cpi.series_id,
        cpi.frequency,
        cpi.cpi_value
    from menu
    left join cpi
        on menu.city = cpi.city
        and menu.price_month = cpi.obs_month

),

common_base as (

    select distinct on (city)
        city,
        price_month as base_month,
        price_index as price_index_at_base,
        unit_price_index as unit_price_index_at_base,
        cpi_value as cpi_value_at_base
    from joined
    where cpi_value is not null
    order by city, (price_month >= {{ index_base_month() }}) desc, price_month

),

rebased as (

    select
        joined.city,
        joined.price_month,
        -- a city with no CPI series at all keeps the menu index's own base
        coalesce(common_base.base_month, menu_base.base_month) as base_month,
        round(
            100 * joined.price_index / coalesce(common_base.price_index_at_base, 100), 3
        ) as menu_price_index,
        round(
            100 * joined.unit_price_index / coalesce(common_base.unit_price_index_at_base, 100), 3
        ) as menu_unit_price_index,
        round(100 * joined.cpi_value / common_base.cpi_value_at_base, 3) as cpi_index,
        joined.restaurant_count,
        joined.item_count
    from joined
    left join common_base on joined.city = common_base.city
    inner join (select distinct city, base_month from menu) as menu_base
        on joined.city = menu_base.city

),

series_of_city as (

    select city, series_id, frequency from {{ ref('cpi_series') }}

)

select
    rebased.city,
    rebased.price_month,
    rebased.base_month,
    rebased.menu_price_index,
    rebased.menu_unit_price_index,
    rebased.cpi_index,
    round(100 * (rebased.menu_price_index / year_ago.menu_price_index - 1), 2) as menu_yoy_pct,
    round(100 * (rebased.cpi_index / year_ago.cpi_index - 1), 2) as cpi_yoy_pct,
    round(rebased.menu_price_index - rebased.cpi_index, 3) as index_gap,
    series_of_city.series_id as cpi_series_id,
    series_of_city.frequency as cpi_frequency,
    rebased.restaurant_count,
    rebased.item_count
from rebased
left join rebased as year_ago
    on rebased.city = year_ago.city
    and year_ago.price_month = (rebased.price_month - interval '1 year')::date
left join series_of_city on rebased.city = series_of_city.city
