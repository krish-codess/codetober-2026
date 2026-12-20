{# Use the configured schema name as-is (staging, intermediate, ...) instead of dbt's default
   <target schema>_<custom schema>. One warehouse, one set of schemas. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ (custom_schema_name or target.schema) | trim }}
{%- endmacro %}


{# The comparison form of a menu string: lower case, symbols and punctuation to single spaces,
   decimal points and fraction slashes kept ("5.5 oz", "1/4 lb"). "Burrito (Chicken)",
   "BURRITO  CHICKEN" and "Burrito - Chicken®" all become "burrito chicken". #}
{% macro normalize_text(column) -%}
    nullif(btrim(regexp_replace(
        regexp_replace(lower({{ column }}), '\.(?!\d)|[^a-z0-9./]+|/(?!\d)', ' ', 'g'),
        '\s+', ' ', 'g')), '')
{%- endmacro %}


{# First day of the month a timestamptz falls in, in UTC regardless of the session time zone. #}
{% macro utc_month(column) -%}
    date_trunc('month', {{ column }} at time zone 'UTC')::date
{%- endmacro %}


{# The month every index and CPI series is rebased to (= 100). #}
{% macro index_base_month() -%}
    date '{{ env_var("MIM_INDEX_BASE_MONTH", "2016-01-01") }}'
{%- endmacro %}
