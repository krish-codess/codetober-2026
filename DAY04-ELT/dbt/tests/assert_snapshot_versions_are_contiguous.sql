-- Type 2 integrity, per item key: exactly one current version, and every expired version ends
-- exactly where the next begins (no gap, no overlap). Returns the violations.

with versions as (

    select
        item_key_id,
        dbt_valid_from,
        dbt_valid_to,
        lead(dbt_valid_from) over (partition by item_key_id order by dbt_valid_from)
            as next_valid_from
    from {{ ref('snap_menu_items') }}

)

select *
from versions
where dbt_valid_to is distinct from next_valid_from
