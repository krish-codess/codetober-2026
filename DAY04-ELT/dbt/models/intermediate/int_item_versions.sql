{{ config(indexes=[{'columns': ['item_id', 'valid_from'], 'unique': true}]) }}

-- The snapshot re-keyed from "name on the menu" to "item": one row per version of each item,
-- contiguous across renames, with the stated portion parsed out of the text.

with versions as (

    select
        snapshot.*,
        identity.item_id
    from {{ ref('snap_menu_items') }} as snapshot
    inner join {{ ref('int_item_identity') }} as identity
        on snapshot.item_key_id = identity.item_key_id

),

continuing as (

    -- A renamed item did not retire: the old name's "missing" row is replaced by the new name's
    -- first version, which starts at the same instant.
    select *
    from versions
    where not (
        dbt_valid_to is null
        and not is_listed
        and exists (
            select 1
            from {{ ref('int_item_key_links') }} as links
            where links.from_key_id = versions.item_key_id and links.is_accepted
        )
    )

),

measured as (

    -- The first "<number> <unit>" in size, then name, then description. Sizes and names state the
    -- portion being sold; a description more often lists a component.
    -- ponytail: first quantity only. "Two 4 oz patties" reads as 4 oz and "920 - 1160 Cal." as
    -- 1160. Comparisons are within one item over time, so a consistent misread still detects a
    -- change; a combo whose components change independently needs a real parser.
    select
        continuing.*,
        regexp_match(
            lower(concat_ws(' ', size_raw, item_name_raw, description_raw)),
            '(\d+/\d+|\d+(?:\.\d+)?)\s*-?\s*(fl\.?\s?oz|oz|ounces?|lbs?|pounds?|grams?|g|ml|pcs?|pieces?|ct|count|inch(?:es)?|in\.|"|cal)(?![a-z])'
        ) as portion_match
    from continuing

),

portioned as (

    select
        *,
        case
            when portion_match[1] like '%/%'
                then split_part(portion_match[1], '/', 1)::numeric
                / nullif(split_part(portion_match[1], '/', 2)::numeric, 0)
            else portion_match[1]::numeric
        end as stated_qty,
        portion_match[2] as stated_unit
    from measured

),

converted as (

    -- Weight and volume are both expressed in ounces: menus write "16 oz" for a steak and a
    -- soda alike, and only changes within one item are ever compared.
    select
        *,
        case
            when stated_unit ~ '^(fl|oz|ounce)' then 'oz'
            when stated_unit ~ '^(lb|pound)' then 'oz'
            when stated_unit ~ '^(g|ml)' then 'oz'
            when stated_unit ~ '^(pc|piece|ct|count)' then 'pieces'
            when stated_unit ~ '^(in|")' then 'inch'
            when stated_unit = 'cal' then 'kcal'
        end as portion_unit,
        round(
            stated_qty * case
                when stated_unit ~ '^(lb|pound)' then 16
                when stated_unit ~ '^g' then 1 / 28.35
                when stated_unit = 'ml' then 1 / 29.57
                else 1
            end,
            2
        ) as portion_qty
    from portioned

),

medians as (

    select
        item_id,
        percentile_cont(0.5) within group (order by price_cents) as median_price_cents
    from converted
    where is_listed
    group by item_id

)

select
    converted.dbt_scd_id as item_version_id,
    converted.item_id,
    converted.item_key_id,
    converted.restaurant_key,
    converted.source_system,
    row_number() over (
        partition by converted.item_id order by converted.dbt_valid_from
    )::integer as version_no,
    converted.dbt_valid_from as valid_from,
    converted.dbt_valid_to as valid_to,
    converted.dbt_valid_to is null as is_current,
    converted.is_listed,
    converted.item_name_raw as item_name,
    converted.section_raw as section,
    converted.size_raw as size,
    converted.description_raw as description,
    converted.description_norm,
    converted.price_cents,
    nullif(converted.portion_qty, 0) as portion_qty,
    case when converted.portion_qty > 0 then converted.portion_unit end as portion_unit,
    -- a decimal point that slipped: $89.50 for a burrito that is $8.95 before and after
    converted.price_cents not between medians.median_price_cents / {{ var('price_outlier_factor') }}
        and medians.median_price_cents * {{ var('price_outlier_factor') }} as is_price_outlier
from converted
inner join medians on converted.item_id = medians.item_id
