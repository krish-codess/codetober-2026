-- Shrinkflation: the stated portion went down and the price per unit went up. A smaller portion
-- with a price cut that fully compensates is a new size, not shrinkflation, and is excluded.

with portion_cuts as (

    select * from {{ ref('fct_item_changes') }} where change_type = 'portion_decrease'

),

priced as (

    select
        *,
        round(
            100.0 * (
                (price_cents_after / portion_qty_after) / (price_cents_before / portion_qty_before)
                - 1
            ),
            2
        ) as unit_price_pct_change
    from portion_cuts

)

select
    priced.change_id as shrinkflation_event_id,
    priced.item_id,
    priced.restaurant_key,
    priced.changed_at as detected_at,
    priced.changed_month as detected_month,
    priced.item_name,
    priced.portion_unit,
    priced.portion_qty_before,
    priced.portion_qty_after,
    priced.pct_change as portion_pct_change,
    priced.price_cents_before,
    priced.price_cents_after,
    round(
        100.0 * (priced.price_cents_after - priced.price_cents_before) / priced.price_cents_before,
        2
    ) as price_pct_change,
    priced.unit_price_pct_change,
    -- a calorie count is weaker evidence than a stated weight or count: recipes get reformulated
    case when priced.portion_unit = 'kcal' then 'calorie count' else 'stated portion' end
        as evidence_basis,
    restaurants.city,
    restaurants.cuisine,
    restaurants.source_system
from priced
inner join {{ ref('dim_restaurant') }} as restaurants
    on priced.restaurant_key = restaurants.restaurant_key
where priced.unit_price_pct_change > 0
