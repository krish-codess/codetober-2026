-- Renames: "this key that appeared is that key that disappeared, under another name".
--
-- A key is the normalised name (plus size), so reformatting never changes it. A real rename does:
-- the old key goes missing and a new key shows up in the same capture. Each such pair in the same
-- restaurant and capture is scored on name similarity (trigrams), description similarity and how
-- close the prices are. Each pair that is the other's best candidate is kept, and is accepted as
-- a rename when its score clears the threshold.
--
-- ponytail: mutual-best matching, not an optimal assignment. Two items swapping names in one
-- capture, or a rename seen only after a capture gap, are missed. Upgrade path: Hungarian
-- assignment per (restaurant, capture) in Python if the miss rate in measurements/matching.md grows.

with versions as (

    select * from {{ ref('snap_menu_items') }}

),

first_seen as (

    select
        item_key_id,
        min(dbt_valid_from) as first_seen_at
    from versions
    group by item_key_id

),

restaurant_first as (

    select
        restaurant_key,
        min(dbt_valid_from) as first_capture_at
    from versions
    group by restaurant_key

),

disappeared as (

    -- keys that are gone and have stayed gone
    select *
    from versions
    where dbt_valid_to is null and not is_listed

),

appeared as (

    -- first version of keys that turned up after the restaurant's first capture
    select versions.*
    from versions
    inner join first_seen
        on versions.item_key_id = first_seen.item_key_id
        and versions.dbt_valid_from = first_seen.first_seen_at
    inner join restaurant_first
        on versions.restaurant_key = restaurant_first.restaurant_key
    where first_seen.first_seen_at > restaurant_first.first_capture_at

),

candidates as (

    select
        disappeared.item_key_id as from_key_id,
        appeared.item_key_id as to_key_id,
        disappeared.restaurant_key,
        appeared.dbt_valid_from as renamed_at,
        disappeared.item_name_raw as from_name,
        appeared.item_name_raw as to_name,
        similarity(disappeared.item_key, appeared.item_key)::numeric as name_similarity,
        similarity(disappeared.description_norm, appeared.description_norm)::numeric
            as description_similarity,
        -- 1 at the same price, 0 at 30% apart or more
        greatest(
            0,
            1 - abs(appeared.price_cents - disappeared.price_cents)::numeric
            / disappeared.price_cents / 0.3
        ) as price_closeness
    from disappeared
    inner join appeared
        on disappeared.restaurant_key = appeared.restaurant_key
        and disappeared.dbt_valid_from = appeared.dbt_valid_from

),

scored as (

    select
        *,
        case
            when description_similarity is null
                then 0.7 * name_similarity + 0.3 * price_closeness
            else 0.45 * name_similarity + 0.35 * description_similarity + 0.2 * price_closeness
        end as match_score
    from candidates

),

ranked as (

    select
        *,
        row_number() over (
            partition by from_key_id order by match_score desc, to_key_id
        ) as from_rank,
        row_number() over (
            partition by to_key_id order by match_score desc, from_key_id
        ) as to_rank
    from scored

)

select
    from_key_id,
    to_key_id,
    restaurant_key,
    renamed_at,
    from_name,
    to_name,
    round(name_similarity, 3) as name_similarity,
    round(description_similarity, 3) as description_similarity,
    round(price_closeness, 3) as price_closeness,
    round(match_score, 3) as match_score,
    -- Rejected pairs stay in the table: they answer "why was this not treated as a rename?" and
    -- they are what the threshold sweep in docs/measurements/matching.md is computed from.
    match_score >= {{ var('rename_match_threshold') }} as is_accepted
from ranked
where from_rank = 1
    and to_rank = 1
