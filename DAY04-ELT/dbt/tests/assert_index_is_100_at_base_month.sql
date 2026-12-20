-- Rebasing invariant: every index series equals 100 in its own base month, and every series has
-- a base-month row. Returns the series that break either rule.

select
    city,
    cuisine,
    base_month,
    max(price_index) filter (where price_month = base_month) as price_index_at_base
from {{ ref('fct_price_index') }}
group by city, cuisine, base_month
having max(price_index) filter (where price_month = base_month) is distinct from 100
    or max(unit_price_index) filter (where price_month = base_month) is distinct from 100
