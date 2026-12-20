# Profile of the real data, and what it changed

The schema and the validation contract were designed after this profile, not before. File: Craigslist `vehicles.csv`
(Austin Reese, CC BY 4.0, via Zenodo record 10457828), 275 MB zipped, 1.45 GB unzipped, MD5
`d7462a2fb71459c76170c24a6fd0578a`. Read by streaming from the zip with only the columns below.

## Shape

- 426,880 rows, 26 columns, 0 duplicate `id`s.
- Posted 2021-04-04 to 2021-05-05. Volume rises from about 3,500 listings a day to 34,000 a day in the last week. The export is a snapshot, and older listings had already expired, so the split by time is uneven in calendar days (it is 60/20/20 by count).
- `description` is free text up to several kilobytes. The model never reads it (it often states the price); the raw file keeps it.

## Missing values

| Column | Missing | Decision |
|---|---|---|
| county | 100% | Ignored. |
| size | 71.8% | Kept; NULL is information. |
| cylinders | 41.6% | Filled from the EPA spec when matched. |
| condition | 40.8% | Kept as NULL. Dealers often omit it, so "not given" carries signal. |
| VIN | 37.7% | Kept; reposts are matched on an odometer fingerprint instead. |
| drive / paint_color | 30.6% / 30.5% | Kept as NULL. |
| type | 21.8% | Kept as NULL. |
| manufacturer | 4.1% | Recovered from the model text when it starts with a make ("Cadilla SRX"), else quarantined. |
| lat / long | 1.5% | Kept as NULL; values outside the US box are nulled. |
| model | 1.2% | Quarantined (also the strings "unknown", "other"). |
| odometer | 1.0% | Kept as NULL. |
| year | 0.3% | Quarantined. |
| posting_date | 68 rows | Quarantined. These are near-empty rows (only price and state). |

## Values that violate the obvious assumptions

- **Price.** 7.7% are exactly $0 and 9.9% are under $500. The most common values are 0, 6995, 7995, 9995. $1 appears 1,951 times. 124 listings are over $200,000; the maximum is $3,736,928,711. → Scope is $500–$250,000. Below that is a placeholder; above, exotica or typos.
- **Odometer.** The most common readings are 100,000, **1** and **0**, then round numbers (200,000; 150,000). The 99.9th percentile is 1,111,111 and the maximum 10,000,000. → 0, 1 and ≥1,000,000 become "unknown" (`odometer_suspect`). Round readings are kept as values, but they do not identify a car (D5).
- **Year.** The minimum is 1900, 2.9% are before 1990, and 133 are 2022 models posted in April 2021. → Before 1990 is out of scope (collectibles); after posting year + 1 is invalid.
- **Model text.** 29,667 distinct strings for about 3,000 real models: "silverado 1500 lt crew", "ram1500 slt 4+4", "f-250 xl regular cab", "Cadilla SRX", "sentra s sedan 4d". 226 contain "$" and 2,038 contain a year. → Parsed against the EPA base-model names (longest prefix), with load ratings kept and a fixed trim vocabulary. 85.2% of listings match a spec; the gap is mostly heavy-duty trucks, which the EPA does not rate.
- **Cylinders** come as "6 cylinders" or "other"; type "SUV" vs everything else lower case; posting dates carry offsets (`2021-04-19T08:13:16-0600`). All normalised.

## The same car, posted again and again

118,264 distinct VINs. 40,280 of them appear more than once (up to 261 times). 67% of repeated VINs were posted in more than one region, and 9% changed price between posts. After validation, 360,863 listings are 210,750 cars: 42% of loaded listings are reposts of a car already listed. A random or listing-level split would put the same car in train and test. → One row per car (its first listing), keyed by VIN, else by an exact-odometer fingerprint (D5). The leakage audit checks that no vehicle key appears in two splits.

## Ingestion outcome (real file)

| | Rows |
|---|---|
| Read | 426,880 |
| Loaded | 360,863 |
| Quarantined | 66,017 |
| `price_placeholder` | 42,088 |
| `year_out_of_scope` | 11,838 |
| `missing_make` | 7,333 |
| `missing_model` | 3,484 |
| `missing_year` | 1,111 |
| `price_out_of_scope` | 95 |
| `missing_posting_date` | 68 |

No row of the real file failed on format (`invalid_*`, `malformed_row`). Those reasons exist for the defects the synthetic generator plants, and for exports with other formatting.
