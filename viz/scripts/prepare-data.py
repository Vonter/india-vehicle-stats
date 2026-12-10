"""Build reproducible, query-sized Parquet tiles from ../data (requires polars)."""
import json
from pathlib import Path
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'viz/static/data'
OUT.mkdir(parents=True, exist_ok=True)
sources = sorted((ROOT / 'data').glob('*.parquet'))
fingerprint = {p.name: [p.stat().st_size, p.stat().st_mtime_ns] for p in sources}
manifest_path = OUT / 'manifest.json'

def publish(manifest):
    # Atomic manifest publication: a failed generation never advertises missing tiles.
    manifest_path.with_suffix('.tmp').write_text(json.dumps(manifest, separators=(',', ':')))
    manifest_path.with_suffix('.tmp').replace(manifest_path)

def registration_frequency():
    """Registered vehicles per state and office; orders long filter lists by popularity."""
    counts = (pl.scan_parquet(sources).filter(pl.col('Metric') == 'Registration Category')
              .group_by('Year', 'State', 'RTO').agg(pl.col('Count').sum()).collect())
    def totals(*keys):
        rows = counts.group_by(*keys).agg(pl.col('Count').sum()).iter_rows()
        return {':'.join(str(k) for k in row[:-1]): row[-1] for row in rows}
    return dict(states=totals('State'), rtos=totals('State', 'RTO'))

if manifest_path.exists():
    old = json.loads(manifest_path.read_text())
    if old.get('version') == 1 and old.get('sources') == fingerprint and all((OUT / p).exists() for p in old['files']):
        if 'frequency' not in old:
            old['frequency'] = registration_frequency()
            publish(old)
            print('Added registration frequencies to the manifest.')
        print('Parquet tiles are up to date.')
        raise SystemExit

manifest = dict(version=1, sources=fingerprint, files={}, years=[], metrics=[], rtos=[], rows=0)
years, metrics, offices = set(), set(), set()

def write(frame, key):
    path = OUT / key
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(path, compression='zstd', statistics=True, row_group_size=16384)
    manifest['files'][key] = path.stat().st_size

for source in sources:
    scan = pl.scan_parquet(source)
    manifest['rows'] += scan.select(pl.len()).collect().item()
    source_years = scan.select('Year').unique().collect()['Year'].to_list()
    offices.update(tuple(r) for r in scan.select('State', 'RTO', 'RTO Name').unique().collect().iter_rows())
    for year in sorted(source_years):
        frame = scan.filter(pl.col('Year') == year).collect().with_columns(pl.col('Name').fill_null('Unclassified / not returned'))
        years.add(year)
        # Month 0 is a precomputed annual value. YTD uses each office's latest
        # available snapshot, never the sum of cumulative monthly counters.
        annual_parts = []
        for (metric,), subset in frame.partition_by('Metric', as_dict=True).items():
            metrics.add(metric)
            keys = ['State', 'RTO', 'Name']
            annual = (subset.sort('Month').group_by(keys).agg(pl.col('Count').last()) if '(YTD)' in metric
                      else subset.group_by(keys).agg(pl.col('Count').sum()))
            annual = annual.with_columns(pl.lit(0).cast(pl.Int64).alias('Month'), pl.lit(metric).alias('Metric'))
            annual_parts.append(annual.select('State', 'RTO', 'Month', 'Metric', 'Name', 'Count'))
        detail = pl.concat([frame.select('State', 'RTO', 'Month', 'Metric', 'Name', 'Count'), *annual_parts])
        for (state,), subset in detail.partition_by('State', as_dict=True).items():
            write(subset.drop('State').sort('Metric', 'RTO', 'Month', 'Name'), f'detail/{year}/{state}.parquet')
        print(f'Prepared {year}: {len(frame):,} observations', flush=True)
manifest['years'] = sorted(years, reverse=True)
manifest['metrics'] = sorted(metrics)
manifest['rtos'] = [dict(state=s, code=c, name=n or f'{s} {c}') for s,c,n in sorted(offices, key=lambda r: (r[0], r[1], r[2] or ''))]
manifest['frequency'] = registration_frequency()
publish(manifest)
print(f"Published {len(manifest['files']):,} tiles; {manifest['rows']:,} source observations.")
