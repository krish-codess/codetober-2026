{% snapshot snap_menu_items %}

{#
  Type 2 history of every menu item, one row per version.

  strategy=check: a new version is opened only when the price, the (normalised) description or
  the listed flag changes. A capture that reformats the menu, or changes nothing, adds no row.
  updated_at=captured_at: versions are dated by when the menu was observed, not by when this
  ran, so dbt_valid_from / dbt_valid_to are real effective and expiry timestamps even though
  the captures are replayed years later.
#}
{{ config(
    unique_key='item_key_id',
    strategy='check',
    check_cols=['price_cents', 'description_norm', 'is_listed'],
    updated_at='captured_at',
) }}

select * from {{ ref('int_menu_items__as_of_cursor') }}

{% endsnapshot %}
