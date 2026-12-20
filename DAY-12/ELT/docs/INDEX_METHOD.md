# How the price index is built, and how it is rebased

Implemented in `dbt/models/marts/fct_price_index.sql` and `fct_inflation_vs_cpi.sql`. The dbt
unit tests `price_index_is_a_chained_geometric_mean_rebased_to_100` and
`cpi_comparison_uses_a_common_base_and_keeps_gaps` check the arithmetic below on hand-written
rows.

## 1. Price panel

`int_item_month_prices` has one row per item and month: the price in effect at the end of the
month, read from the Type 2 history. A price is carried forward from the capture that set it
until the restaurant's last capture and never beyond. Versions where the item is off the menu,
and prices flagged as typos, contribute no row.

## 2. Basket

For month *t* the basket is every item with a row in both *t* and *t-1*. That is the whole
definition of "consistent": an item is compared only with itself one month earlier. An item
that was added, retired or temporarily missing does not contribute a price change it did not
have. Because the panel is keyed by `item_id`, an item that was renamed stays in the basket.

A city-and-cuisine month whose basket has fewer than `min_basket_items` (5) items publishes no
value, and the chain resumes at the next month that has one (DECISIONS.md, D16).

## 3. Relatives and aggregation

    item relative        r(i,t)  = p(i,t) / p(i,t-1)
    restaurant relative  R(j,t)  = geometric mean of r(i,t) over the items i of restaurant j
    cell relative        C(c,t)  = geometric mean of R(j,t) over the restaurants j of cell c

A cell is a city and cuisine, or a whole city (`cuisine = 'all'`). Averaging within the
restaurant first means a 150-item menu weighs the same as a 20-item one. The geometric mean
(a Jevons index) is the standard elementary aggregate when there are no expenditure weights,
and unlike an arithmetic mean of relatives it does not drift upward when chained.

## 4. Chaining

    chain(c,t) = C(c,t0+1) * C(c,t0+2) * ... * C(c,t)

computed as the exponential of a running sum of logs.

## 5. Rebasing

    index(c,t) = 100 * chain(c,t) / chain(c,b)

*b* is the base month: `MIM_INDEX_BASE_MONTH` (default 2016-01) when the cell has a value for
it, otherwise the first month the cell has. `base_month` on every row records which. The dbt
test `assert_index_is_100_at_base_month` fails the build if any series is not exactly 100 in
its base month.

Rebasing divides a whole series by one constant. Levels change; month-on-month and
year-on-year changes do not. To use another base, set `MIM_INDEX_BASE_MONTH` and rebuild;
nothing upstream of the two index models is affected.

## 6. Comparison with official CPI

`fct_inflation_vs_cpi` puts the whole-city menu index next to the BLS CPI-U "Food away from
home" series for that city (`dbt/seeds/cpi_series.csv`). Both are rebased to one common month:
the first month at or after the configured base in which the city has both a menu index and a
published CPI value. (Several metro series are bimonthly, so the configured base month itself
may have no CPI value.)

    cpi_index(t) = 100 * cpi(t) / cpi(common base)

Months with no published CPI value stay null. Nothing is interpolated.

## 7. Per-unit index

`unit_price_index` repeats steps 3 to 5 with price / stated portion in place of price, for
items whose portion is known in both months in the same unit; other items use their plain price
relative. The two indexes are identical until a portion changes. After a portion cut the
per-unit index is higher, and the gap is the size of the hidden price rise in index points.

## What the index is not

- Not expenditure-weighted. CPI weights by spending; this weights restaurants equally.
- Not quality-adjusted beyond stated portions.
- Blind between captures. Prices move in steps at capture dates, so the monthly path between
  two captures is flat and then jumps; year-on-year changes are more meaningful than monthly ones.
- Subject to revision at its recent end: a restaurant not yet captured in the latest months is
  absent from them until its next capture arrives.
