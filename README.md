# india-vehicle-stats

Dataset of vehicle permit, registration, revenue and transaction statistics for India. Sourced from [Parivahan Vahan Sewa](https://vahan.parivahan.gov.in/vahan4dashboard/) and the [Parivahan Analytics dashboard](https://analytics.parivahan.gov.in/analytics/publicdashboard/vahan?lang=en).

Explore the dataset [here](https://india-vehicle-stats.pages.dev)

*Note: The Vahan Dashboard portal was replaced by the Parivahan Analytics portal in August 2026. The data reported on the new portal and the structure of the data are different compared to the old portal. Certain datapoints are no longer published on the new portal, and hence are not published in versions of this dataset since the portal migration. To view the last snapshot of the dataset fetched from the old Vahan Dashboard portal, view the repository state at the [50c06a](https://github.com/Vonter/india-vehicle-stats/tree/50c06a91a92efe9a86249dbe1db425d8b45bccb8) commit.*

## Data

* [vehicle-statistics.parquet](data/vehicle-statistics.parquet): Vehicle permit, registration, revenue and transaction statistics, as Parquet file.
* [vehicle-statistics.csv.zip](https://github.com/Vonter/india-vehicle-stats/releases/latest/download/vehicle-statistics.csv.zip): Vehicle permit, registration, revenue and transaction statistics, as compressed CSV file.

Historical decades use matching `vehicle-statistics-YYYY.parquet` files in [data/](data/) and `vehicle-statistics-YYYY.csv.zip` files in the [latest release](https://github.com/Vonter/india-vehicle-stats/releases/latest). The unsuffixed files cover 2020–2026. Earlier partitions contain available records from previous decades. Coverage varies by year, state and metric.

For remaining datasets and more details, refer to the [DATA.md](DATA.md).

## Visualization

The source code for the [data explorer and dataset visualization tool](https://india-vehicle-stats.pages.dev) is in the [viz/](viz/) directory.

## Scripts

- [fetch.py](fetch.py): Fetches resumable raw reports for registrations, permits, revenue and transactions.
- [parse.py](parse.py): Validates reports and generates datasets, including decade partitions.
- [common.py](common.py): Shared portal clients, query planning and source validation.

## License

This india-vehicle-stats dataset is made available under the Open Database License: http://opendatacommons.org/licenses/odbl/1.0/.
Some individual contents of the database are under copyright by Ministry of Road Transport & Highways, India.

You are free:

* **To share**: To copy, distribute and use the database.
* **To create**: To produce works from the database.
* **To adapt**: To modify, transform and build upon the database.

As long as you:

* **Attribute**: You must attribute any public use of the database, or works produced from the database, in the manner specified in the ODbL. For any use or redistribution of the database, or works produced from it, you must make clear to others the license of the database and keep intact any notices on the original database.
* **Share-Alike**: If you publicly use any adapted version of this database, or works produced from an adapted database, you must also offer that adapted database under the ODbL.
* **Keep open**: If you redistribute the database, or an adapted version of it, then you may use technological measures that restrict the work (such as DRM) as long as you also redistribute a version without such measures.

## Generating

Install Python 3.11+ and the dependencies in `requirements.txt` (or run with `uv run`).

```sh
# Fetch monthly metrics
python fetch.py --legacy --state ALL --year 2026

# Export decade datasets
python parse.py --legacy --year 2026 --publish
```

Use `--start YYYY-MM-DD --end YYYY-MM-DD` for another period and `--state KA --rto 1` for an office. Monthly collections require whole months; the current month may end today.

## Credits

- [Parivahan Vahan Sewa](https://vahan.parivahan.gov.in/vahan4dashboard/)
- [Parivahan Analytics dashboard](https://analytics.parivahan.gov.in/analytics/publicdashboard/vahan?lang=en)

## AI Declaration

Components of this repository, including code and documentation, were written with assistance from AI.
