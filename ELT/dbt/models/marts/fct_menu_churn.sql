-- Menu churn by restaurant type and cuisine, per calendar year.
--
-- Counted on item identity, so a renamed item is neither a retirement nor an addition. Items on
-- a restaurant's first capture are its opening menu, not additions.

with changes as (

    select
        changes.*,
        restaurants.restaurant_type,
        restaurants.cuisine,
        restaurants.first_captured_at
    from {{ ref('fct_item_changes') }} as changes
    inner join {{ ref('dim_restaurant') }} as restaurants
        on changes.restaurant_key = restaurants.restaurant_key

),

events as (

    select
        restaurant_type,
        cuisine,
        extract(year from changed_month)::integer as churn_year,
        count(*) filter (
            where change_type = 'item_added' and changed_at > first_captured_at
        )::integer as items_added,
        count(*) filter (where change_type = 'item_retired')::integer as items_retired,
        count(*) filter (where change_type = 'item_returned')::integer as items_returned,
        count(*) filter (where change_type = 'item_renamed')::integer as items_renamed
    from changes
    group by 1, 2, 3

),

active_at_start as (

    -- items on the menu in January of the year
    select
        restaurants.restaurant_type,
        restaurants.cuisine,
        extract(year from prices.price_month)::integer as churn_year,
        count(*)::integer as items_at_start,
        count(distinct prices.restaurant_key)::integer as restaurant_count
    from {{ ref('int_item_month_prices') }} as prices
    inner join {{ ref('dim_restaurant') }} as restaurants
        on prices.restaurant_key = restaurants.restaurant_key
    where extract(month from prices.price_month) = 1
    group by 1, 2, 3

)

select
    events.restaurant_type,
    events.cuisine,
    events.churn_year,
    coalesce(active_at_start.restaurant_count, 0) as restaurant_count,
    coalesce(active_at_start.items_at_start, 0) as items_at_start,
    events.items_added,
    events.items_retired,
    events.items_returned,
    events.items_renamed,
    -- share of the January menu retired during the year
    round(100.0 * events.items_retired / nullif(active_at_start.items_at_start, 0), 2)
        as retire_rate_pct,
    round(100.0 * events.items_added / nullif(active_at_start.items_at_start, 0), 2)
        as add_rate_pct,
    events.churn_year = extract(year from current_date)::integer as is_partial_year
from events
left join active_at_start
    on events.restaurant_type = active_at_start.restaurant_type
    and events.cuisine = active_at_start.cuisine
    and events.churn_year = active_at_start.churn_year
