"""Independent source totals for the browser's integration checks."""
import json
from pathlib import Path
import polars as pl
root = Path(__file__).resolve().parents[2]
manifest = json.loads((root / 'viz/static/data/manifest.json').read_text())
year = max(manifest['years'])
scan = pl.scan_parquet(str(root / 'data/*.parquet'))
cases = [
    dict(path='/', year=year, metric='Registration Category'),
    dict(path='/rto', year=year, state='KA', metric='Registration Category'),
    dict(path='/category', year=year, state='KA', rto=1, month=1, metric='Registration Fuel', category='PETROL'),
    dict(path='/month', year=year-1, state='MH', metric='Registration Category'),
    dict(path='/category', year=year, state='DL', metric='Revenue (YTD)'),
    dict(path='/category', year=year, metric='Registration Manufacturer'),
    dict(path='/month', year=2018, state='TN', metric='Registration Category'),
    dict(path='/', year=[year, year-1], metric='Registration Fuel'),
    dict(path='/rto', year=year, rto=['KA:1', 'TN:1'], metric='Registration Category'),
    dict(path='/rto', year=year-1, state=['KA', 'TN'], month=[2, 5], metric='Registration Category'),
    dict(path='/month', year=year, state='DL', month=[6, 12], metric='Revenue (YTD)'),
    # Single series of the Compare checks.
    dict(path='/rto', year=year, rto='KA:1', metric='Registration Category'),
    dict(path='/month', year=year, state='KA', month=3, metric='Registration Fuel'),
]
for case in cases:
    selected = lambda key: case[key] if isinstance(case[key], list) else [case[key]]
    frame = scan.filter(pl.col('Year').is_in(selected('year')), pl.col('Metric') == case['metric'])
    for key, col in [('state','State'),('rto','RTO'),('month','Month'),('category','Name')]:
        if key in case:
            values = selected(key)
            # YTD values are cumulative: several months count only the latest snapshot.
            if key == 'month' and '(YTD)' in case['metric']:
                values = [max(values)]
            if key == 'rto' and any(':' in str(v) for v in values):
                pairs = [str(v).split(':') for v in values]
                frame = frame.filter(pl.any_horizontal([(pl.col('State') == st) & (pl.col('RTO') == int(code)) for st, code in pairs]))
                continue
            frame = frame.filter(pl.col(col).is_in(values))
    if '(YTD)' in case['metric'] and not case.get('month'):
        frame = frame.sort('Month').group_by('State','RTO','Name').agg(pl.col('Count').last())
    case['expected'] = frame.select(pl.col('Count').sum()).collect().item()
print(json.dumps(cases))
