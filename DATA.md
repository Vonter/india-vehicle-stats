# india-vehicle-stats

The source data is fetched from [Parivahan Vahan Sewa](https://vahan.parivahan.gov.in/vahan4dashboard/) and the [Parivahan Analytics dashboard](https://analytics.parivahan.gov.in/analytics/publicdashboard/vahan?lang=en).

## Data Dictionary

| Variable | Type | Description |
|----------|------|-------------|
| State | string | Two-letter state/union territory code (e.g., KA for Karnataka, DL for Delhi) |
| RTO | int64 | Regional Transport Office numeric code (1-999) |
| RTO Name | string | Full name of the Regional Transport Office |
| Year | int64 | Calendar year of the record |
| Month | int64 | Month of the record (1-12) |
| Metric | string | Category of measurement being tracked |
| Name | string | Name of specific item/category within the metric |
| Count | int64 | Numerical value/count for the metric-name combination |

Published statistics use one file per calendar decade. The unsuffixed
`vehicle-statistics.parquet` contains 2020–2026. `vehicle-statistics-2010.parquet`
contains 2010–2019. Earlier files follow the same convention. Each has a matching
`.csv.zip` export, published as a GitHub release asset. Empty decades have no file.
Combine all partitions to read the complete dataset. Every partition uses the
dictionary above.

| Parquet file | Compressed CSV file | Observed years |
|---|---|---|
| [`vehicle-statistics.parquet`](data/vehicle-statistics.parquet) | [`vehicle-statistics.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics.csv.zip) | 2020–2026 |
| [`vehicle-statistics-2010.parquet`](data/vehicle-statistics-2010.parquet) | [`vehicle-statistics-2010.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-2010.csv.zip) | 2010–2019 |
| [`vehicle-statistics-2000.parquet`](data/vehicle-statistics-2000.parquet) | [`vehicle-statistics-2000.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-2000.csv.zip) | 2000–2009 |
| [`vehicle-statistics-1990.parquet`](data/vehicle-statistics-1990.parquet) | [`vehicle-statistics-1990.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-1990.csv.zip) | 1990–1999 |
| [`vehicle-statistics-1980.parquet`](data/vehicle-statistics-1980.parquet) | [`vehicle-statistics-1980.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-1980.csv.zip) | 1980–1989 |
| [`vehicle-statistics-1970.parquet`](data/vehicle-statistics-1970.parquet) | [`vehicle-statistics-1970.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-1970.csv.zip) | 1970–1979 |
| [`vehicle-statistics-1960.parquet`](data/vehicle-statistics-1960.parquet) | [`vehicle-statistics-1960.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-1960.csv.zip) | 1960–1969 |
| [`vehicle-statistics-1950.parquet`](data/vehicle-statistics-1950.parquet) | [`vehicle-statistics-1950.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-1950.csv.zip) | 1953–1959 |
| [`vehicle-statistics-1890.parquet`](data/vehicle-statistics-1890.parquet) | [`vehicle-statistics-1890.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-1890.csv.zip) | 1899 |
| [`vehicle-statistics-1800.parquet`](data/vehicle-statistics-1800.parquet) | [`vehicle-statistics-1800.csv.zip`](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics-1800.csv.zip) | 1800 |

## Metric Categories

The dataset includes 11 metric categories. Current collections also include `Permit (Total)`, `Revenue (Total)`, `Revenue (YTD)`, `Transaction (Total)` and `Transaction (YTD)`:

1. **Permit Category** (Private Bus Permit, Heavy Goods Vehicle (HGV), Light Goods Vehicle (LGV), Local Car Taxi Permit, etc.)
2. **Permit Purpose** (Fresh Permit, Permit Variation/Endorsement, Renewal of Permit, Special Permit, Temporary Permit, etc.)
3. **Permit Type** (Contract Carriage Permit, Goods Permit, Stage Carriage Permit, Private Service Vehicle Permit, All India Tourist Permit, etc.)
4. **Registration Category** (Vehicle categories including Heavy Goods Vehicle, Heavy Motor Vehicle, Heavy Passenger Vehicle, Light Goods Vehicle, Light Motor Vehicle, etc.)
5. **Registration Class** (Specific vehicle classes such as Agricultural Tractor, Ambulance, Bus, Construction Equipment Vehicle, etc.)
6. **Registration Fuel** (Fuel types including Diesel, Electric (BOV), Petrol, Petrol/Hybrid, Petrol/Ethanol, CNG, LPG, etc.)
7. **Registration Manufacturer** (Name of the vehicle manufacturer such as Maruti Suzuki India Pvt Ltd, Mahindra & Mahindra Limited, Bajaj Auto Ltd, etc.)
8. **Registration Standard** (Emission standards including Bharat Stage IV, Bharat Stage VI, Bharat (Trem) Stage III A, etc.)
9. **Revenue (Fee)** (Alteration of Motor Vehicle, Change of Address in RC, Conversion from Paper RC to Smart Card, Learner's License fees, Registration fees, etc.)
10. **Revenue (Tax)** (Tax collections including MV Tax (Motor Vehicle Tax), Labour Cess, Additional MV Tax, Road Safety Tax/Cess, etc.)
11. **Transaction** (Various RTO transactions including Add/Modify Nominee, Alteration of Motor Vehicle, NOC-related transactions, License renewals and conversions, etc.)

## Data Quality Notes

- Data is aggregated monthly by RTO and metric combinations
- Some records may contain missing or null values in categorical fields
- Counts may differ from the latest portal values; current-year and current-month values are provisional.
- Revenue values are INR; other values are counts. YTD values are cumulative from January and must not be added to monthly totals.
- Zero-valued observations are retained.
- Unsupported periods preserve existing values during publication. Unavailable data must not be interpreted as zero.
- Permit `Unclassified / not returned` values represent source-null records or residuals reconciled against controls, rather than named permit purposes.
- Short or inconsistent unlabelled receipt/transaction series publish only verified YTD counters. Monthly transaction block selection is inferred and flagged in metadata.
