# India Vehicle Stats

Responsive SvelteKit data terminal for the Parivahan datasets in `../data/`. Uses SveltePlot for charts and hyparquet in a dedicated Web Worker for Parquet queries. Uses self-hosted Public Sans and IBM Plex Mono fonts, with a pure-black AMOLED, blue/white theme.

## Run

From this directory:

```sh
pnpm install
pnpm dev
```

Data preparation requires Python 3.11+ and `polars` (already included in the repository's Python dependencies). The launcher uses `../.venv/bin/python` if available, otherwise `python3`. Set `PYTHON` to override it. Install the repository dependencies with `uv sync` if needed.

`predev` and `prebuild` generate query tiles automatically. An unchanged source dataset skips regeneration. To run preparation explicitly:

```sh
pnpm data:prepare
```

## Explore

The top bar picks how the table groups the selection:

- `/` State: states and union territories (default: current calendar year, Registration Manufacturer).
- `/rto` RTO: transport offices.
- `/month` Month: monthly totals.
- `/category`: metric values, with the tab named after the metric (Manufacturer, Fuel, Vehicle class, Tax, …).
- `/compare` Compare: side-by-side series (see below).

Compare turns one filter's selections into separate series instead of summing them. `by` picks the filter (`state`, `rto`, `year`, `month`), and that filter's box gets an accent border. States and RTOs each become a line on the monthly chart. Years and months get a Region chart instead: grouped bars per region, switchable between states and RTOs (`region=state|rto`; it defaults to RTOs once a single state or any RTO is selected). Clicking a region narrows the comparison to it. Every mode also shows a Category chart with a bar per series, labelled with its value, under each of the top categories. The table lists categories as rows by default; `rows=state|rto|month` lists those instead, offering only what differs from the compared variable (comparing states, for example, offers RTOs and months). Columns are the series, with a totals row, a sticky name column, and per-column sorting (`sort=<series>-desc`). `show=share` shows each value as a share of its column's total, which suits comparing distributions between regions of different size. Charts draw up to eight series, told apart by colour, with a legend on each chart. Comparing states drops the RTO filter; if a link still combines them, a note names the states left empty and offers to clear it. Switching modes resets every filter except the metric, then starts from the five largest states or RTOs, the current and previous year, or the past five complete months. With no states or RTOs selected, the page asks for a pick rather than charting all of them. The Compare tab picks its mode from the filter that already holds several values, defaulting to months. The worker splits every series in the same pass over the tiles, so comparing costs about one query.

```text
/compare?by=rto&rto=KA:1&rto=KA:3&metric=Registration+Manufacturer&show=share
```

Every view shows three charts: the top states (or RTOs, on the RTO view or once a state or RTO is selected), the monthly totals, and the top categories. On desktop, charts sit on the left and the table on the right; narrower screens stack them. Clicking or tapping a bar or table row drills down: state → its RTOs → their categories; month → its categories; category → filtered. Moving between views or drilling down clears the table filter; clicking the current view's tab resets all filters.

Each table column sorts on click: names A→Z, then Z→A, then back to the default (largest first); numbers largest first, then smallest first, then default. The `sort` parameter holds the choice (`name-asc`, `value-desc`, `share-asc`, …).

Filters come in three groups: Region (state, RTO), Time (year, month) and Category (metric and its categories, labelled after the metric). RTOs can be picked without a state. State, RTO, year, month and category accept several selections (repeated URL parameters); metric stays single because metrics measure different things. Filters, the table filter and sort live in the URL, so browser history and the Share button reproduce the selection. Example:

```text
/category?state=KA&rto=KA:1&year=2025&year=2026&month=1&metric=Registration+Fuel&category=PETROL&category=DIESEL
```

Filters are searchable comboboxes with fuzzy matching: words in any order, abbreviations (`mrt szk`) and small typos (`karntaka`). State, RTO and category lists with more than 25 entries are ordered by frequency: states and RTOs by total registrations (precomputed into the manifest), categories by their total for the current selection. Years stay newest first. Selecting several years turns the monthly chart into a continuous timeline; selecting months limits it to those months. For YTD metrics, several months count only the latest selected month, because the values are cumulative.

Numbers from one lakh upward display in lakh/crore with two decimals (`26.35L`, `3.19Cr`); smaller values stay whole, and table cells show the exact figure on hover. RTOs display as `KA01 (Bengaluru Central)`; category values are title-cased, keeping acronyms such as `TVS`, `BYD` and `CNG`. The headline reads as e.g. `3.19Cr registrations across 1,419 RTOs in 12 months`, counting only offices and months that report data for the current filters. The table's first column header has a filter box; CSV export sits below the table and includes every matching row, not just the visible page. The default year always follows the browser's current calendar year; if that year has no source records, the page explicitly shows no data.

## Data architecture

The supplied data contains roughly 159 million observations across decade partitions. Shipping those as JavaScript row objects would consume excessive memory. `scripts/prepare-data.py` uses Polars to produce reproducible, Zstandard-compressed Parquet tiles under ignored `static/data/`:

- `detail/<year>/<state>.parquet`: office/month/metric/category observations, sorted by metric and office, with 16,384-row groups and statistics.
- `manifest.json`: available years, metrics, office labels, tile byte lengths and registration totals per state/RTO. Known lengths avoid HEAD requests.

Every query reads office-level tiles, so the headline's office count is exact for any filter combination (state-level aggregates can't count distinct offices across months or categories). The browser reads only the selected years and states, up to six tiles at a time, and only the selected metric's row groups; selecting a state makes national views faster. hyparquet performs column projection and predicate pruning over HTTP byte ranges. A per-file range cache avoids duplicate reads within a query. Hosts without Range support fall back to fetching the relevant tile, not the entire source dataset.

Decoding and aggregation run in a module Web Worker, one row group at a time. At most one decoded batch is retained per active query; obsolete queries stop at the next batch boundary and cannot overwrite newer results. The worker retains up to 12 compact query results. Only aggregates are sent to Svelte, and tables render 25 rows per page. Worker startup and network cache conditions affect real load times.

Month `0` inside generated tiles represents the annual rollup. For YTD metrics this is each office/category's latest available snapshot; cumulative monthly values are never summed. Monthly charts display reported observations only. Missing observations are not manufactured as zeros. Registration breakdowns are alternatives, never summed together. Revenue uses INR. Partial periods remain provisional. Source observations and source files remain unchanged.

After updating `../data/`, rerun preparation or start/build again. Generated assets total about 112 MB for the supplied data and must be included in deployments; they are not committed. To force regeneration after editing the pipeline, remove `static/data/manifest.json`.

## Validation and deployment

```sh
pnpm check
pnpm build
pnpm preview
```

`build/` is a static SPA. The fallback page is `index.html`; Cloudflare Pages serves it for any path that isn't a real file because the build has no top-level `404.html`, so no `_redirects` rule is needed (a `.html` rewrite target there becomes a 308 redirect). Other hosts need an SPA fallback to `index.html` for direct links such as `/rto`, while serving `/data/*` as real files. Cache rules are in `static/_headers`. Range support is recommended. Data responses revalidate to avoid serving old tile bytes after regeneration.

For integration checks, start the dev server separately, then:

```sh
pnpm exec playwright install chromium
pnpm test:e2e
# Or use installed Google Chrome:
PLAYWRIGHT_CHANNEL=chrome pnpm test:e2e
```

Set `VIZ_URL` to test another server. Tests independently calculate totals from original Parquet files with Polars, compare national/state/RTO/month/value/history/manufacturer/YTD browser results, and exercise pagination, search permalink restoration, CSV download, mobile overflow, fuzzy filter search, frequency ordering, chart tooltips and clearing filters.

Data attribution: [Parivahan Vahan Sewa / Ministry of Road Transport & Highways](https://vahan.parivahan.gov.in/vahan4dashboard/). Database licensed under [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/); see the repository's `LICENSE` and `DATA.md`.
