-- Menu price index per city and cuisine (and per city across cuisines, cuisine = 'all').
--
-- Method: chained matched-model Jevons index.
--   1. Basket. For each month, the items priced at the end of both that month and the month
--      before. An item is the same item across renames (item_id), so a rename does not drop it
--      from the basket and a new or retired item never contributes a price change it did not have.
--   2. Price relative of an item = this month's price / last month's price.
--   3. Restaurant relative = geometric mean of its items' relatives, so a 150-item menu does not
--      outweigh a 20-item one.
--   4. Cell relative = geometric mean of the restaurant relatives in the city and cuisine.
--      A cell-month with fewer than `min_basket_items` matched items is left out: the chain
--      carries on from the previous month as if no price had been observed.
--   5. The index is the running product of cell relatives, rebased so the base month = 100.
--
-- unit_price_index is the same index on price per unit of stated portion wherever the portion is
-- known in both months in the same unit. The two indexes are equal until a portion changes; the
-- gap between them is shrinkflation expressed as inflation.
--
-- Rebasing: index = 100 * chain(month) / chain(base month). The base month is
-- MIM_INDEX_BASE_MONTH (2016-01) when the cell has data for it, otherwise the first month the
-- cell has; base_month says which. Changing the base rescales every value of a series by one
-- constant and changes no growth rate.

with prices as (

    select * from {{ ref('int_item_month_prices') }}

),

item_relatives as (

    select
        this_month.item_id,
        this_month.restaurant_key,
        this_month.price_month,
        ln(this_month.price_cents::numeric / last_month.price_cents) as ln_price_relative,
        ln(
            case
                when this_month.portion_unit = last_month.portion_unit
                    then (this_month.price_cents / this_month.portion_qty)
                    / (last_month.price_cents / last_month.portion_qty)
                else this_month.price_cents::numeric / last_month.price_cents
            end
        ) as ln_unit_price_relative
    from prices as this_month
    inner join prices as last_month
        on this_month.item_id = last_month.item_id
        and this_month.price_month = (last_month.price_month + interval '1 month')::date

),

restaurant_relatives as (

    select
        restaurant_key,
        price_month,
        avg(ln_price_relative) as ln_price_relative,
        avg(ln_unit_price_relative) as ln_unit_price_relative,
        count(*) as item_count
    from item_relatives
    group by restaurant_key, price_month

),

cell_relatives as (

    select
        restaurants.city,
        coalesce(restaurants.cuisine, 'all') as cuisine,
        restaurant_relatives.price_month,
        avg(restaurant_relatives.ln_price_relative) as ln_price_relative,
        avg(restaurant_relatives.ln_unit_price_relative) as ln_unit_price_relative,
        count(*)::integer as restaurant_count,
        sum(restaurant_relatives.item_count)::integer as item_count
    from restaurant_relatives
    inner join {{ ref('dim_restaurant') }} as restaurants
        on restaurant_relatives.restaurant_key = restaurants.restaurant_key
    group by grouping sets (
        (restaurants.city, restaurants.cuisine, restaurant_relatives.price_month),
        (restaurants.city, restaurant_relatives.price_month)
    )
    -- a basket this thin is one bad match away from a wrong number: publish nothing for the month
    having sum(restaurant_relatives.item_count) >= {{ var('min_basket_items') }}

),

chained as (

    select
        *,
        sum(ln_price_relative) over cell_history as ln_chain,
        sum(ln_unit_price_relative) over cell_history as ln_unit_chain
    from cell_relatives
    window cell_history as (partition by city, cuisine order by price_month)

),

bases as (

    select distinct on (city, cuisine)
        city,
        cuisine,
        price_month as base_month,
        ln_chain as ln_chain_at_base,
        ln_unit_chain as ln_unit_chain_at_base
    from chained
    -- the configured base month if the cell has it, else the cell's first month
    order by city, cuisine, (price_month = {{ index_base_month() }}) desc, price_month

)

select
    chained.city,
    chained.cuisine,
    chained.price_month,
    round(100 * exp(chained.ln_chain - bases.ln_chain_at_base), 3) as price_index,
    round(100 * exp(chained.ln_unit_chain - bases.ln_unit_chain_at_base), 3) as unit_price_index,
    round(100 * (exp(chained.ln_price_relative) - 1), 4) as monthly_pct_change,
    bases.base_month,
    chained.restaurant_count,
    chained.item_count
from chained
inner join bases
    on chained.city = bases.city
    and chained.cuisine = bases.cuisine
