-- Each index names the query it serves; docs/explain/ holds EXPLAIN ANALYZE before and after.

-- Q1 "recent orders for an account" (the workload's short read):
--   select ... from app.orders where account_id = $1 order by created_at desc limit 10
-- Also covers the foreign-key lookup on account_id.
create index orders_account_recent on app.orders (account_id, created_at desc);

-- Q2 "revenue by region and day over a date range" (the workload's long analytics read):
--   ... where o.created_at >= $1 and o.created_at < $2 group by region, day
-- Rows arrive roughly in created_at order, so a BRIN index is ~1000x smaller than a btree and
-- still prunes most of the table. Late arrivals widen block ranges; see docs/explain/.
create index orders_created_brin on app.orders using brin (created_at) with (pages_per_range = 32);
