-- item_key_id -> item_id. An item keeps the id of the first key it was ever seen under, however
-- many times it is renamed afterwards (A -> B -> C all carry A's id).

with recursive links as (

    select from_key_id, to_key_id from {{ ref('int_item_key_links') }} where is_accepted

),

item_keys as (

    select distinct item_key_id, restaurant_key from {{ ref('snap_menu_items') }}

),

chain as (

    select
        item_keys.item_key_id,
        item_keys.item_key_id as item_id,
        0 as rename_count
    from item_keys
    where not exists (select 1 from links where links.to_key_id = item_keys.item_key_id)

    union all

    select
        links.to_key_id as item_key_id,
        chain.item_id,
        chain.rename_count + 1 as rename_count
    from chain
    inner join links on chain.item_key_id = links.from_key_id

)

select
    chain.item_key_id,
    chain.item_id,
    item_keys.restaurant_key,
    chain.rename_count
from chain
inner join item_keys on chain.item_key_id = item_keys.item_key_id
