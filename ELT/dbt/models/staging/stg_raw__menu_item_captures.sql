-- One row per raw menu line, cleaned but not yet deduplicated or judged.
select
    file_sha256,
    line_no,
    source_system,
    restaurant_key,
    restaurant_name,
    restaurant_type,
    city,
    cuisine,
    captured_at,
    {{ utc_month('captured_at') }} as captured_month,
    source_url,
    loaded_at,
    nullif(btrim(regexp_replace(section, '\s+', ' ', 'g')), '') as section_raw,
    btrim(regexp_replace(item_name, '\s+', ' ', 'g')) as item_name_raw,
    nullif(btrim(regexp_replace(description, '\s+', ' ', 'g')), '') as description_raw,
    nullif(btrim(regexp_replace(size, '\s+', ' ', 'g')), '') as size_raw,
    {{ normalize_text('section') }} as section_norm,
    -- a name made only of symbols has no comparison form; fall back to the name itself
    coalesce({{ normalize_text('item_name') }}, lower(btrim(item_name))) as item_name_norm,
    {{ normalize_text('description') }} as description_norm,
    {{ normalize_text('size') }} as size_norm,
    price_cents
from {{ source('raw', 'menu_item_capture') }}
