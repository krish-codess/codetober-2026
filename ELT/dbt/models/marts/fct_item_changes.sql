-- Every change to every item, classified. One version transition can carry several changes
-- (a rename together with a price rise is two rows), and a portion change is reported on its own
-- row whether or not the price moved: that separation is what makes shrinkflation visible.

with versions as (

    select * from {{ ref('int_item_versions') }}

),

transitions as (

    select
        versions.*,
        lag(item_key_id) over item_history as prev_item_key_id,
        lag(is_listed) over item_history as prev_is_listed,
        lag(item_name) over item_history as prev_item_name,
        lag(description) over item_history as prev_description,
        lag(description_norm) over item_history as prev_description_norm,
        lag(price_cents) over item_history as prev_price_cents,
        lag(portion_qty) over item_history as prev_portion_qty,
        lag(portion_unit) over item_history as prev_portion_unit,
        lag(is_price_outlier) over item_history as prev_is_price_outlier
    from versions
    window item_history as (partition by item_id order by valid_from)

),

measured as (

    select
        *,
        round(100.0 * (price_cents - prev_price_cents) / prev_price_cents, 2) as price_pct_change,
        case
            when portion_unit = prev_portion_unit
                then round(100.0 * (portion_qty - prev_portion_qty) / prev_portion_qty, 2)
        end as portion_pct_change
    from transitions

),

flagged as (

    select
        *,
        coalesce(abs(portion_pct_change) >= {{ var('portion_change_min_pct') }}, false)
            as portion_changed
    from measured

),

classified as (

    select
        flagged.*,
        changes.change_type,
        changes.value_before,
        changes.value_after,
        changes.pct_change
    from flagged
    cross join lateral (
        values
        ('item_added', version_no = 1, null, item_name, null::numeric),
        ('item_retired', not is_listed and prev_is_listed, prev_item_name, null, null),
        ('item_returned', is_listed and not prev_is_listed, null, item_name, null),
        ('item_renamed', item_key_id <> prev_item_key_id, prev_item_name, item_name, null),
        (
            case when price_cents > prev_price_cents then 'price_increase' else 'price_decrease' end,
            is_listed and price_cents <> prev_price_cents
            and not is_price_outlier and not prev_is_price_outlier,
            to_char(prev_price_cents / 100.0, 'FM$990.00'),
            to_char(price_cents / 100.0, 'FM$990.00'),
            price_pct_change
        ),
        (
            case when portion_pct_change < 0 then 'portion_decrease' else 'portion_increase' end,
            is_listed and portion_changed,
            prev_portion_qty::text || ' ' || prev_portion_unit,
            portion_qty::text || ' ' || portion_unit,
            portion_pct_change
        ),
        (
            'description_rewrite',
            is_listed and prev_is_listed and not portion_changed
            and description_norm is distinct from prev_description_norm,
            prev_description,
            description,
            null
        )
    ) as changes (change_type, applies, value_before, value_after, pct_change)
    where changes.applies

)

select
    md5(item_version_id || '|' || change_type) as change_id,
    item_id,
    restaurant_key,
    item_version_id,
    valid_from as changed_at,
    {{ utc_month('valid_from') }} as changed_month,
    change_type,
    item_name,
    value_before,
    value_after,
    pct_change,
    prev_price_cents as price_cents_before,
    price_cents as price_cents_after,
    case when portion_unit = prev_portion_unit then prev_portion_qty end as portion_qty_before,
    case when portion_unit = prev_portion_unit then portion_qty end as portion_qty_after,
    case when portion_unit = prev_portion_unit then portion_unit end as portion_unit
from classified
