-- One row per series and month: the value from the most recently loaded file (latest vintage).
select distinct on (o.series_id, o.obs_month)
    o.series_id,
    o.obs_month,
    o.value as cpi_value,
    o.loaded_at
from {{ source('raw', 'cpi_observation') }} as o
order by o.series_id, o.obs_month, o.loaded_at desc, o.file_sha256
