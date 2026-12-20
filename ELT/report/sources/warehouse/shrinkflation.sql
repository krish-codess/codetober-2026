select e.*, r.restaurant_name, i.item_label
from marts.fct_shrinkflation_events e
join marts.dim_restaurant r using (restaurant_key)
join marts.dim_item i using (item_id)
