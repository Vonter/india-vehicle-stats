"""Parse saved VAHAN reports and publish Parquet datasets and CSV ZIPs."""

import argparse
import common
import hashlib
import json
import logging
import os
import polars as pl
import shutil
import tempfile
import zipfile
from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

# Build registration cross-tabs or legacy monthly metrics from validated snapshots.

DIMENSION_NAMES = {
    "maker": "manufacturer",
    "fuel": "fuel",
    "class": "vehicle_class",
    "category": "vehicle_category",
    "group": "vehicle_category_group",
    "norms": "emission_standard",
    "type": "transport_type",
    "owner": "owner_type",
    "status": "vehicle_status",
    "archive": "archive_status",
    "ev": "electric_vehicle_type",
    "manufacturing": "manufacturing_year",
    "state": "state",
    "rto": "rto",
    "month": "month",
    "year": "calendar_year",
    "fiscal": "financial_year",
    "last5fiscal": "last_five_financial_years",
    "total": "total",
}
LABELS = {value: DIMENSION_NAMES[alias] for alias, value in common.AXES.items()}
LABELS.update({name: name for name in common.LEGACY_MEASURES})
GRANULARITIES = {"day": "daily", "week": "weekly", "month": "monthly", "year": "annual"}
TIME_FIELDS = {"fromYear", "toYear", "fromDate", "toDate", "timePeriod"}
SELECTIONS = {
    "vehicleMakers": "filter_manufacturers",
    "vehicleFuels": "filter_fuels",
    "vehicleClasses": "filter_vehicle_classes",
    "vehicleSubCategories": "filter_vehicle_categories",
    "vehicleCategoryGroup": "filter_vehicle_category_groups",
    "vehicleEmissions": "filter_emission_standards",
    "vehicleType": "filter_transport_types",
    "vehicleOwnerType": "filter_owner_types",
    "vehicleStatus": "filter_vehicle_statuses",
    "archivedFlags": "filter_archive_statuses",
    "evType": "filter_electric_vehicle_types",
}
FILTER_SCHEMA = {
    **{name: pl.List(pl.String) for name in SELECTIONS.values()},
    "filter_manufacturers_csv": pl.String,
    "filter_valid_fitness_only": pl.Boolean,
    "filter_delhi_ncr_only": pl.Boolean,
}
PUBLIC_SCHEMA = {
    "state_name": pl.String,
    "rto_name": pl.String,
    "period_start": pl.Date,
    "period_end": pl.Date,
    "row_value": pl.String,
    "column_value": pl.String,
    "registrations": pl.Int64,
    "state_code": pl.String,
    "rto_code": pl.Int64,
    "geographic_level": pl.String,
    "period_granularity": pl.String,
    "row_dimension": pl.String,
    "column_dimension": pl.String,
}
TRAILING_COLUMNS = [
    "state_code",
    "rto_code",
    "geographic_level",
    "period_granularity",
    "row_dimension",
    "column_dimension",
]
SCHEMA = {
    **{name: dtype for name, dtype in PUBLIC_SCHEMA.items() if name not in TRAILING_COLUMNS},
    **FILTER_SCHEMA,
    "query_id": pl.String,
    "fetched_at": pl.Datetime("us", "UTC"),
    "source_filters_json": pl.String,
    "quality_flags": pl.List(pl.String),
    **{name: PUBLIC_SCHEMA[name] for name in TRAILING_COLUMNS},
}
SORT_COLUMNS = [
    "state_code",
    "rto_code",
    "period_start",
    "period_end",
    "period_granularity",
    "row_dimension",
    "column_dimension",
    "row_value",
    "column_value",
    "query_id",
]


def population(params):
    """Preserve pooled selections as typed lists, never as duplicated facts."""
    values = {}
    for field, name in SELECTIONS.items():
        selected = params.get(field)
        if isinstance(selected, str):
            selected = [selected] if selected else []
        values[name] = sorted(set(selected)) if selected else None
    values.update(
        {
            "filter_manufacturers_csv": params.get("selectedMakersCsv") or None,
            "filter_valid_fitness_only": str(params.get("fitnessCheck", "0")) == "1",
            "filter_delhi_ncr_only": str(params.get("delhiNcr", "0")) == "1",
        }
    )
    return values


class PopulationSummary:
    """Move only genuinely shared selections out of the public fact table."""

    def __init__(self):
        self.shared = None
        self.varying = set()

    def add(self, parameters):
        filters = population(parameters)
        if self.shared is None:
            self.shared = filters.copy()
        else:
            for name in list(self.shared):
                if self.shared[name] != filters[name]:
                    self.varying.add(name)
                    del self.shared[name]
        return filters

    @property
    def public_columns(self):
        return (
            [name for name in PUBLIC_SCHEMA if name not in TRAILING_COLUMNS]
            + [name for name in FILTER_SCHEMA if name in self.varying]
            + TRAILING_COLUMNS
        )

    def metadata(self, coverage):
        return {
            "schema_version": "3",
            "population_filters": json.dumps(self.shared or {}, sort_keys=True),
            "varying_filter_columns": json.dumps(
                [name for name in FILTER_SCHEMA if name in self.varying]
            ),
            "coverage": json.dumps(coverage, sort_keys=True),
        }


def state_names(raw_dir):
    """Use catalogue labels when available; never guess missing state names."""
    names = {}
    for path in sorted(raw_dir.glob("catalog-*.json")):
        catalog = common.read_json(path)
        for option in catalog.get("options", {}).get("stateMultiple", []):
            names[option["value"]] = option["label"]
    return names


def selected_jobs(args, first, last):
    """Deduplicate plans and reject overlapping windows for the same query family."""
    seen, intervals = (set(), defaultdict(list))
    for path in sorted((args.raw_dir / "plans").glob("*.json")):
        plan = common.read_json(path)
        expected = plan.pop("plan_id")
        if common.fingerprint(plan) != expected:
            raise ValueError(f"Plan checksum mismatch: {path}")
        plan["plan_id"] = expected
        for job in common.jobs(plan):
            if not common.matching(job, args, first, last) or job["query_id"] in seen:
                continue
            seen.add(job["query_id"])
            params = {k: v for k, v in job["parameters"].items() if k not in TIME_FIELDS}
            family = common.fingerprint(
                {
                    "state": job["state"],
                    "rto": job["rto"],
                    "source": job.get("source"),
                    "parameters": params,
                }
            )
            window = (job["period_start"], job["period_end"])
            previous = intervals[family]
            index = bisect_left(previous, window)
            if (
                index
                and previous[index - 1][1] >= window[0]
                or (index < len(previous) and previous[index][0] <= window[1])
            ):
                raise ValueError(
                    "Overlapping source windows; select a separate raw directory for this snapshot"
                )
            previous.insert(index, window)
            yield job


def build(args):
    legacy_mode = getattr(args, "legacy", False)
    if legacy_mode:
        return build_legacy(args)
    first, last = common.date_range(args)
    if args.states and "ALL" in args.states and (args.states != ["ALL"]):
        raise ValueError("Use ALL alone or select specific states")
    if args.rtos and (not args.states or len(args.states) != 1 or args.states == ["ALL"]):
        raise ValueError("--rto requires exactly one state")
    if args.states == ["ALL"]:
        args.states = None
    if (
        args.output.resolve() == Path("data/vehicle-crosstab.parquet").resolve()
        or args.output.resolve() == Path("data/vehicle-statistics.parquet").resolve()
    ):
        raise ValueError(
            "This output uses a different schema; vehicle-statistics.parquet requires --legacy"
        )
    debug_output = args.debug_dir / args.output.name
    if debug_output.resolve() == args.output.resolve():
        raise ValueError("Public and debug datasets need different paths")
    if args.debug_dir.resolve().is_relative_to(Path("data").resolve()):
        raise ValueError("--debug-dir must be outside data/")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.debug_dir.mkdir(parents=True, exist_ok=True)
    names = state_names(args.raw_dir)
    populations = PopulationSummary()
    rows, parts, total, planned, complete = ([], 0, 0, 0, 0)
    with (
        tempfile.TemporaryDirectory(prefix=".vahan-", dir=args.output.parent) as temp,
        tempfile.TemporaryDirectory(prefix=".vahan-", dir=args.debug_dir) as debug_temp,
    ):
        temp = Path(temp)
        debug_temp = Path(debug_temp)

        def flush():
            nonlocal parts, total
            if rows:
                pl.DataFrame(rows, schema=SCHEMA).write_parquet(temp / f"part-{parts:08}.parquet")
                total += len(rows)
                parts += 1
                rows.clear()

        with (debug_temp / "queries.jsonl").open("w") as manifest:
            for job in selected_jobs(args, first, last):
                planned += 1
                directory = common.query_directory(args.raw_dir, job["query_id"])
                if not common.valid_raw(directory):
                    if args.allow_partial:
                        continue
                    raise ValueError(
                        f"Missing/invalid query {job['query_id']}; resume fetch or use --allow-partial"
                    )
                meta = common.read_json(directory / "query.json")
                cells = common.read_json(directory / "cells.json")
                if (
                    len(cells) != meta["cell_count"]
                    or sum((c["count"] for c in cells)) != meta["count_sum"]
                ):
                    raise ValueError("Saved query totals do not reconcile")
                if len(
                    {(c.get("dimension"), c["row_name"], c["column_name"]) for c in cells}
                ) != len(cells):
                    raise ValueError("Duplicate source cells")
                complete += 1
                params = job["parameters"]
                quality = [
                    meta.get("transformation", "source_report"),
                    *meta.get("quality_flags", []),
                ]
                if common.AXES["manufacturing"] in (params["yAxis"], params["xAxis"]):
                    quality.append("unverified_manufacturing_year")
                row_common = {
                    "state_code": job["state"],
                    "state_name": names.get(job["state"]),
                    "rto_code": int(job["rto"]) if job["rto"] else None,
                    "rto_name": job["rto_name"],
                    "geographic_level": "rto" if job["rto"] else "state",
                    "period_start": date.fromisoformat(job["period_start"]),
                    "period_end": date.fromisoformat(job["period_end"]),
                    "period_granularity": GRANULARITIES[job["grain"]],
                    "row_dimension": LABELS[params["yAxis"]],
                    "column_dimension": LABELS[params["xAxis"]],
                    **populations.add(params),
                    "query_id": job["query_id"],
                    "fetched_at": datetime.fromisoformat(meta["fetched_at"]),
                    "source_filters_json": json.dumps(meta["parameters"], sort_keys=True),
                    "quality_flags": quality,
                }
                manifest.write(
                    json.dumps(
                        {
                            **job,
                            "fetched_at": meta["fetched_at"],
                            "cell_count": meta["cell_count"],
                            "count_sum": meta["count_sum"],
                            "quality_flags": quality,
                            "metrics": meta.get(
                                "metrics", [common.LEGACY_METRICS.get(params["yAxis"])]
                            ),
                            "classification_coverage": meta.get("classification_coverage"),
                            "control_total": meta.get("control_total"),
                            "unit": meta.get("unit", "registrations"),
                            "monthly_coverage": meta.get("monthly_coverage"),
                            "detail_unreturned": meta.get("detail_unreturned", 0),
                            "series_selection": meta.get("series_selection"),
                        }
                    )
                    + "\n"
                )
                for cell in cells:
                    if type(cell["count"]) is not int or cell["count"] < 0:
                        raise ValueError("Invalid registration count")
                    rows.append(
                        {
                            **row_common,
                            "row_dimension": cell.get("dimension", row_common["row_dimension"]),
                            "row_value": cell["row_name"],
                            "column_value": cell["column_name"],
                            "registrations": cell["count"],
                        }
                    )
                    if len(rows) >= 100000:
                        flush()
        flush()
        if not planned:
            raise ValueError("No matching query plans; check scope and --grain")
        target = debug_temp / "dataset.parquet"
        if parts:
            pl.scan_parquet(temp / "part-*.parquet").sort(
                SORT_COLUMNS, nulls_last=False
            ).sink_parquet(target)
        else:
            pl.DataFrame(schema=SCHEMA).write_parquet(target)
        public_target = temp / "public.parquet"
        coverage = dict(
            schema_version=3,
            planned=planned,
            complete=complete,
            missing=planned - complete,
            rows=total,
            grain=args.grain,
            plan_complete=planned == complete,
        )
        metadata = populations.metadata(coverage)
        public = pl.scan_parquet(target).select(populations.public_columns)
        public.sink_parquet(public_target, metadata=metadata)
        common.write_json(debug_temp / "coverage.json", coverage)
        target.replace(debug_output)
        (debug_temp / "queries.jsonl").replace(str(debug_output) + ".queries.jsonl")
        (debug_temp / "coverage.json").replace(str(debug_output) + ".coverage.json")
        public_target.replace(args.output)
        for suffix in (".queries.jsonl", ".coverage.json"):
            Path(str(args.output) + suffix).unlink(missing_ok=True)
    if not getattr(args, "keep_source_files", False):
        cleaned = common.prune_processed_sources(args.raw_dir, str(debug_output) + ".queries.jsonl")
        logging.info(
            "Removed %s processed source files (%s bytes)",
            cleaned["files_removed"],
            cleaned["bytes_freed"],
        )
    print(
        f"{total:,} cells from {complete:,}/{planned:,} queries → {args.output}; debug → {debug_output}"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    common.scope_arguments(parser)
    parser.add_argument(
        "--output",
        type=Path,
        help="Default: data/vehicle-timeseries.parquet; data/vehicle-statistics.parquet with --legacy",
    )
    parser.add_argument(
        "--debug-dir",
        type=Path,
        default=Path("debug/datasets"),
        help="Full dataset and metadata destination",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Export successes and report missing queries in coverage",
    )
    parser.add_argument(
        "--keep-source-files",
        action="store_true",
        help="Retain downloaded HTML/report payloads after publishing a checkpoint",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Merge validated monthly metrics and export decade Parquet/CSV ZIP files",
    )
    parser.add_argument(
        "--split-decades",
        type=Path,
        metavar="DATASET",
        help="Rebuild decade partitions and CSV ZIPs from an existing dataset",
    )
    args = parser.parse_args(argv)
    try:
        if args.split_decades:
            split(args.split_decades, args.debug_dir / "decades")
            return 0
        if args.publish and (not args.legacy or args.allow_partial):
            raise ValueError("--publish requires --legacy and complete query coverage")
        common.legacy_configure(args)
        args.output = args.output or Path(
            "data/vehicle-statistics.parquet" if args.legacy else "data/vehicle-timeseries.parquet"
        )
        args.debug_dir.mkdir(parents=True, exist_ok=True)
        if args.publish:
            output = args.output
            with tempfile.TemporaryDirectory(
                prefix=".snapshot-", dir=args.debug_dir.parent
            ) as temp:
                args.output = Path(temp) / "generated.parquet"
                build(args)
                manifest = Path(str(args.debug_dir / args.output.name) + ".queries.jsonl")
                publish(
                    args.output,
                    manifest,
                    output,
                    args.debug_dir / "publication",
                    *common.date_range(args),
                )
            if pl.read_parquet_metadata(output).get("partitioning") != "decade":
                split(output, args.debug_dir / "decades")
        else:
            build(args)
            export_archive(args.output)
        return 0
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        logging.error("%s", error)
        return 2


# Stream legacy snapshots directly into eight-column Parquet checkpoints.


def snapshot(job, root):
    if not common.valid_raw(root):
        raise ValueError(f"Missing/invalid query {job['query_id']}")
    meta, cells = (common.read_json(root / "query.json"), common.read_json(root / "cells.json"))
    common.legacy_validate_cells(job, cells)
    if len(cells) != meta["cell_count"] or sum((c["count"] for c in cells)) != meta["count_sum"]:
        raise ValueError("Saved query totals do not reconcile")
    if len({(c.get("dimension"), c["row_name"], c["column_name"]) for c in cells}) != len(cells):
        raise ValueError("Duplicate source cells")
    return (meta, cells)


def records(job, cells, first=None, last=None):
    months = {
        label: datetime.strptime(label, "%Y-%b").date()
        for label in {c["column_name"] for c in cells}
    }
    for cell in cells:
        count = cell["count"]
        if type(count) is not int or count < 0:
            raise ValueError("Invalid legacy count")
        month = months[cell["column_name"]]
        if (
            first
            and month < first
            or (last and month > last)
            or month > date.fromisoformat(job["period_end"])
        ):
            continue
        dimension = cell.get("dimension")
        metric = (
            common.LEGACY_DIMENSION_METRICS[dimension]
            if dimension
            else common.LEGACY_METRICS[job["parameters"]["yAxis"]]
        )
        yield dict(
            State=job["state"],
            RTO=int(job["rto"]),
            **{"RTO Name": job["rto_name"]},
            Year=month.year,
            Month=month.month,
            Metric=metric,
            Name=cell["row_name"],
            Count=count,
        )


def build_legacy(args):
    first, last = common.date_range(args)
    common.legacy_validate_range(first, last, common.legacy_snapshot_ends(args.raw_dir))
    if args.states and "ALL" in args.states and (args.states != ["ALL"]):
        raise ValueError("Use ALL alone or select specific states")
    if args.states == ["ALL"]:
        args.states = None
    if args.rtos and (not args.states or len(args.states) != 1):
        raise ValueError("--rto requires exactly one state")
    output = args.output
    debug = args.debug_dir / output.name
    if (
        output.resolve() == Path("data/vehicle-crosstab.parquet").resolve()
        or output.resolve() == debug.resolve()
    ):
        raise ValueError("Choose separate legacy and debug dataset paths")
    if args.debug_dir.resolve().is_relative_to(Path("data").resolve()):
        raise ValueError("--debug-dir must be outside data/")
    output.parent.mkdir(parents=True, exist_ok=True)
    args.debug_dir.mkdir(parents=True, exist_ok=True)
    rows, parts, planned, complete, source_rows = ([], [], 0, 0, 0)
    available = set()
    with tempfile.TemporaryDirectory(prefix=".legacy-", dir=args.debug_dir) as directory:
        directory = Path(directory)

        def flush():
            if rows:
                target = directory / f"part-{len(parts):06}.parquet"
                pl.DataFrame(rows, schema=common.LEGACY_SCHEMA).write_parquet(target)
                parts.append(target)
                rows.clear()

        manifest = directory / "queries.jsonl"
        with manifest.open("w") as stream:
            for job in selected_jobs(args, first, last):
                planned += 1
                root = common.query_directory(args.raw_dir, job["query_id"])
                if not common.valid_raw(root):
                    if args.allow_partial:
                        continue
                    raise ValueError(f"Missing/invalid query {job['query_id']}; resume fetch")
                meta, cells = snapshot(job, root)
                complete += 1
                source_rows += len(cells)
                metrics = meta.get(
                    "metrics", [common.LEGACY_METRICS.get(job["parameters"]["yAxis"])]
                )
                available.update((metric for metric in metrics if metric))
                stream.write(
                    json.dumps({**job, **meta, "query_id": job["query_id"], "metrics": metrics})
                    + "\n"
                )
                for record in records(job, cells, first, last):
                    rows.append(record)
                    if len(rows) >= 100000:
                        flush()
        flush()
        if not planned:
            raise ValueError("No matching query plans; check scope and --grain")
        frame = (
            pl.scan_parquet(parts) if parts else pl.DataFrame(schema=common.LEGACY_SCHEMA).lazy()
        )
        total = frame.select(pl.len()).collect().item()
        coverage = dict(
            schema_version=1,
            planned=planned,
            complete=complete,
            missing=planned - complete,
            rows=total,
            source_rows=source_rows,
            grain="month",
            plan_complete=planned == complete,
            period_start=str(first) if first else None,
            period_end=str(last) if last else None,
        )
        if set(common.LEGACY_METRICS.values()) <= available and complete == planned:
            keys = ["State", "RTO", "Year", "Month"]
            differences = (
                frame.filter(pl.col("Metric").is_in(common.LEGACY_METRICS.values()))
                .group_by(keys + ["Metric"])
                .agg(pl.col("Count").sum())
                .group_by(keys)
                .agg(
                    pl.col("Count").min().alias("minimum"),
                    pl.col("Count").max().alias("maximum"),
                    pl.col("Metric").n_unique().alias("metrics"),
                )
                .filter(
                    (pl.col("minimum") != pl.col("maximum"))
                    | (pl.col("metrics") < 5) & (pl.col("maximum") > 0)
                )
                .collect()
            )
            historical = differences.filter(pl.col("Year") < date.today().year)
            if historical.height:
                common.write_json(
                    args.debug_dir / "registration-mismatches.json", historical.to_dicts()
                )
                raise ValueError("Registration monthly totals disagree across legacy metrics")
            coverage["provisional_registration_differences"] = differences.to_dicts()
        metadata = dict(
            schema_version="1",
            available_metrics=json.dumps(sorted(available)),
            coverage=json.dumps(coverage),
        )
        target = directory / "public.parquet"
        frame.sort(common.LEGACY_SORT_COLUMNS).sink_parquet(target, metadata=metadata)
        debug_target = directory / "debug.parquet"
        shutil.copyfile(target, debug_target)
        debug_target.replace(debug)
        manifest.replace(str(debug) + ".queries.jsonl")
        common.write_json(str(debug) + ".coverage.json", coverage)
        target.replace(output)
    if not getattr(args, "keep_source_files", False):
        common.prune_processed_sources(args.raw_dir, str(debug) + ".queries.jsonl")
    logging.info("%s legacy cells from %s/%s queries → %s", total, complete, planned, output)


# Merge validated legacy cells and publish matching Parquet/CSV archives.

KEYS = ["State", "RTO", "Year", "Month", "Metric"]


def signature(frame):
    return (
        frame.select(
            pl.len().alias("rows"), pl.struct(pl.all()).hash(seed=47).sum().alias("content_hash")
        )
        .collect(engine="streaming")
        .row(0, named=True)
    )


def validate(frame):
    if frame.collect_schema() != pl.Schema(common.LEGACY_SCHEMA):
        raise ValueError("Unexpected legacy schema")
    invalid = frame.filter(
        pl.any_horizontal(pl.all().is_null())
        | (pl.col("Count") < 0)
        | ~pl.col("Month").is_between(1, 12)
    )
    if invalid.select(pl.len()).collect(engine="streaming").item():
        raise ValueError("Null or invalid legacy cells")
    for state in frame.select("State").unique().collect(engine="streaming")["State"]:
        if (
            frame.filter(pl.col("State") == state)
            .group_by(KEYS + ["Name"])
            .len()
            .filter(pl.col("len") > 1)
            .select(pl.len())
            .collect(engine="streaming")
            .item()
        ):
            raise ValueError("Duplicate legacy cells")


def sorted_sink(frame, target, metadata):
    """Sort one office at a time, keeping national publication within bounded memory."""
    with tempfile.TemporaryDirectory(prefix=".sorted-", dir=target.parent) as directory:
        merged = Path(directory) / "merged.parquet"
        frame.sink_parquet(merged, row_group_size=100000)
        frame = pl.scan_parquet(merged)
        groups = (
            frame.select("State", "RTO").unique().sort("State", "RTO").collect(engine="streaming")
        )
        parts = []
        for number, (state, rto) in enumerate(groups.iter_rows()):
            part = Path(directory) / f"{number:05}.parquet"
            frame.filter((pl.col("State") == state) & (pl.col("RTO") == rto)).sort(
                common.LEGACY_SORT_COLUMNS
            ).sink_parquet(part, row_group_size=100000)
            parts.append(part)
            if number % 100 == 0:
                logging.info("Sorted %s/%s office partitions", number + 1, groups.height)
        result = (
            pl.scan_parquet(parts) if parts else pl.DataFrame(schema=common.LEGACY_SCHEMA).lazy()
        )
        result.sink_parquet(target, metadata=metadata, row_group_size=100000)


def replacement_scopes(manifest, first=None, last=None, candidates=None):
    """Coalesce coverage intervals before matching existing or newly generated keys."""
    from collections import defaultdict

    intervals = defaultdict(list)

    def month_index(value):
        point = date.fromisoformat(value) if isinstance(value, str) else value
        return point.year * 12 + point.month - 1

    lower, upper = (month_index(first) if first else 0, month_index(last) if last else 120000)
    for job in manifest:
        periods = job.get("replacement_periods", [[job["period_start"], job["period_end"]]])
        for start, end in periods:
            for metric in job["metrics"]:
                if not metric:
                    continue
                stop = month_index(end)
                begin = stop if metric.endswith("(YTD)") else month_index(start)
                begin, stop = (max(begin, lower), min(stop, upper))
                if begin <= stop:
                    intervals[job["state"], int(job["rto"]), metric].append((begin, stop))
    rows = []
    for (state, rto, metric), windows in intervals.items():
        merged = []
        for start, end in sorted(windows):
            if merged and start <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        rows.extend(
            (
                dict(State=state, RTO=rto, Metric=metric, _from=start, _to=end)
                for start, end in merged
            )
        )
    schema = dict(State=pl.String, RTO=pl.Int64, Metric=pl.String, _from=pl.Int64, _to=pl.Int64)
    ranges = pl.DataFrame(rows, schema=schema).lazy()
    if candidates is None:
        result = ranges.with_columns(
            pl.int_ranges("_from", pl.col("_to") + 1).alias("_month")
        ).explode("_month")
    else:
        result = (
            candidates.select(KEYS)
            .unique()
            .with_columns((pl.col("Year") * 12 + pl.col("Month") - 1).alias("_month"))
            .join(ranges, on=["State", "RTO", "Metric"])
            .filter(pl.col("_month").is_between(pl.col("_from"), pl.col("_to")))
        )
    return result.select(
        "State",
        "RTO",
        (pl.col("_month") // 12).alias("Year"),
        (pl.col("_month") % 12 + 1).alias("Month"),
        "Metric",
    ).unique()


def write_archive(frame, path, member):
    """Stream a CSV ZIP and verify its contents and CRC before publication."""
    digest = hashlib.sha256()
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        with archive.open(member, "w", force_zip64=True) as stream:

            class Writer:
                def write(self, data):
                    stream.write(data)
                    digest.update(data)
                    return len(data)

            frame.sink_csv(Writer())
    with zipfile.ZipFile(path) as archive:
        if archive.namelist() != [member]:
            raise ValueError(f"Unexpected ZIP members: {path}")
        with archive.open(member) as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest.hexdigest():
                raise ValueError(f"CSV ZIP roundtrip failed: {path}")
    return digest.hexdigest()


def export_archive(path):
    target = path.with_suffix(".csv.zip")
    with tempfile.TemporaryDirectory(prefix=".csv-", dir=target.parent) as temp:
        staged = Path(temp) / target.name
        digest = write_archive(pl.scan_parquet(path), staged, path.with_suffix(".csv").name)
        staged.replace(target)
    return digest


def export_stale_archives(dataset):
    """Create CSV ZIPs for partitions whose archive is missing or older than the Parquet."""
    for path in dataset_paths(Path(dataset)):
        archive = path.with_suffix(".csv.zip")
        if not archive.exists() or archive.stat().st_mtime < path.stat().st_mtime:
            export_archive(path)
            logging.info("%s exported", archive.name)


def publish(generated, manifest_path, output, debug_dir, first=None, last=None):
    output = Path(output)
    if output.exists() and pl.read_parquet_metadata(output).get("partitioning") == "decade":
        return publish_partitioned(generated, manifest_path, output, Path(debug_dir), first, last)
    return _publish(generated, manifest_path, output, debug_dir, first, last)


def _publish(
    generated, manifest_path, output, debug_dir, first=None, last=None, extra_metadata=None
):
    """Replace only successfully fetched scope/month/metric combinations."""
    manifest = [json.loads(line) for line in Path(manifest_path).read_text().splitlines()]
    metadata = pl.read_parquet_metadata(generated)
    coverage = json.loads(metadata["coverage"])
    if not coverage["plan_complete"] or coverage["complete"] != len(manifest):
        raise ValueError("Cannot publish incomplete collection")
    fresh = pl.scan_parquet(generated)
    validate(fresh)
    output, debug_dir = (Path(output), Path(debug_dir))
    baseline = (
        pl.scan_parquet(output)
        if output.exists()
        else pl.DataFrame(schema=common.LEGACY_SCHEMA).lazy()
    )
    candidates = pl.concat([baseline.select(KEYS), fresh.select(KEYS)])
    debug_dir.mkdir(parents=True, exist_ok=True)
    scope_path = debug_dir / "replacement-scopes.parquet"
    replacement_scopes(manifest, first, last, candidates).sort(KEYS).sink_parquet(
        scope_path, row_group_size=100000
    )
    scopes = pl.scan_parquet(scope_path)
    if fresh.join(scopes, on=KEYS, how="anti").select(pl.len()).collect(engine="streaming").item():
        raise ValueError("Generated cells lie outside replacement scopes")
    output, debug_dir = (Path(output), Path(debug_dir))
    output.parent.mkdir(parents=True, exist_ok=True)
    debug_dir.mkdir(parents=True, exist_ok=True)
    paths = [output, output.with_suffix(".csv.zip")]
    original = {path: common.checksum(path) for path in paths if path.exists()}
    backup = debug_dir / "before"
    backup.mkdir(exist_ok=True)
    for path, expected in original.items():
        saved = backup / path.name
        if saved.exists() and common.checksum(saved) != expected:
            raise ValueError(f"Backup belongs to another publication: {saved}")
        if not saved.exists():
            shutil.copy2(path, saved)
    preserved = baseline.join(scopes, on=KEYS, how="anti")
    untouched = signature(preserved)
    metrics = sorted(
        scopes.select("Metric").unique().collect(engine="streaming")["Metric"].to_list()
    )
    report = dict(
        status="validated",
        coverage=coverage,
        refreshed_metrics=metrics,
        detail_unreturned_records=sum((job.get("detail_unreturned", 0) for job in manifest)),
        metric_units={
            metric: "INR" if metric.startswith("Revenue (") else "count" for metric in metrics
        },
        preserved=untouched,
        refreshed=signature(fresh),
        snapshot_fetched_at=dict(
            first=min((j["fetched_at"] for j in manifest)),
            last=max((j["fetched_at"] for j in manifest)),
        ),
        classification_coverage=[
            {
                key: job.get(key)
                for key in (
                    "state",
                    "rto",
                    "measure",
                    "metrics",
                    "period_start",
                    "classification_coverage",
                    "quality_flags",
                    "series_selection",
                    "monthly_coverage",
                    "detail_unreturned",
                )
            }
            for job in manifest
            if job.get("classification_coverage")
            or job.get("quality_flags")
            or job.get("monthly_coverage")
        ],
        preserved_unavailable_metrics=sorted(
            {"Revenue (Fee)", "Revenue (Tax)", "Transaction"} - set(metrics)
        ),
        unavailable_scopes=[
            {
                k: job.get(k)
                for k in (
                    "state",
                    "rto",
                    "period_start",
                    "period_end",
                    "available_years",
                    "quality_flags",
                )
            }
            for job in manifest
            if job.get("source") == "old_dashboard" and (not job["metrics"])
        ],
        notes=[
            "December/current-month values are provisional.",
            "Unclassified permits are source-null records or validated residuals, not allocations to known purposes.",
            "Transaction monthly block selection is inferred from the unfiltered annual counter.",
            "Unlabelled short series are retained in raw metadata; only their YTD counter is published.",
            "Named permit classifications are partial where detail_unreturned is nonzero; no unreturned record is assigned to a known category/purpose.",
        ],
    )
    with tempfile.TemporaryDirectory(prefix=".legacy-update-", dir=output.parent) as temporary:
        temporary = Path(temporary)
        target = temporary / output.name
        previous_metadata = pl.read_parquet_metadata(output) if output.exists() else {}
        available = sorted(
            set(baseline.select("Metric").unique().collect(engine="streaming")["Metric"])
            | set(fresh.select("Metric").unique().collect(engine="streaming")["Metric"])
        )
        previous_metadata.update(
            available_metrics=json.dumps(available),
            legacy_update=json.dumps(
                {key: value for key, value in report.items() if key != "classification_coverage"}
            ),
            metric_coverage=json.dumps(report["classification_coverage"]),
        )
        previous_metadata.update(extra_metadata or {})
        merged = pl.concat([preserved, fresh])
        if previous_metadata.get("partitioning") == "decade":
            summary = describe(merged)
            previous_metadata.update(
                partition_coverage=json.dumps(summary),
                available_metrics=json.dumps(sorted(summary["metric_rows"])),
            )
        sorted_sink(merged, target, previous_metadata)
        final = pl.scan_parquet(target)
        if signature(final.join(scopes, on=KEYS, how="anti")) != untouched:
            raise ValueError("Unrelated historical rows changed")
        if signature(final.join(scopes, on=KEYS, how="semi")) != report["refreshed"]:
            raise ValueError("Refreshed rows changed during merge")
        zipped = temporary / paths[1].name
        report["csv_sha256"] = write_archive(final, zipped, output.with_suffix(".csv").name)
        report["final"] = signature(final)
        report["files"] = {p.name: common.checksum(p) for p in (target, zipped)}
        common.write_json(debug_dir / "validation.json", report)
        if any(
            (not p.exists() or common.checksum(p) != expected for p, expected in original.items())
        ):
            raise ValueError("Published files changed while preparing update")
        replaced = []
        try:
            for source, destination in zip((target, zipped), paths):
                source.replace(destination)
                replaced.append(destination)
        except OSError:
            for destination in replaced:
                if (backup / destination.name).exists():
                    shutil.copy2(backup / destination.name, destination)
                else:
                    destination.unlink(missing_ok=True)
            raise
    report.update(status="published", published_at=datetime.now(timezone.utc).isoformat())
    common.write_json(debug_dir / "validation.json", report)
    return report


# Split legacy statistics and CSV archives into validated decade partitions.


def partition_path(dataset, decade, latest):
    return dataset if decade == latest else dataset.with_name(f"{dataset.stem}-{decade}.parquet")


def dataset_paths(dataset):
    if pl.read_parquet_metadata(dataset).get("partitioning") != "decade":
        return [dataset]
    return [dataset, *sorted(dataset.parent.glob(f"{dataset.stem}-[0-9][0-9][0-9][0-9].parquet"))]


def describe(frame):
    result = (
        frame.select(
            pl.len().alias("rows"),
            pl.col("Year").min().alias("first_year"),
            pl.col("Year").max().alias("last_year"),
            (pl.col("Year") * 100 + pl.col("Month")).min().alias("first_month"),
            (pl.col("Year") * 100 + pl.col("Month")).max().alias("last_month"),
            (pl.col("Count") == 0).sum().alias("zero_rows"),
            (pl.col("Count") > 0).sum().alias("positive_rows"),
            pl.col("Year").filter(pl.col("Count") > 0).min().alias("first_nonzero_year"),
            pl.col("Year").filter(pl.col("Count") > 0).max().alias("last_nonzero_year"),
            (pl.col("Count") < 0).sum().alias("negative_rows"),
            (~pl.col("Month").is_between(1, 12)).sum().alias("invalid_months"),
        )
        .collect(engine="streaming")
        .row(0, named=True)
    )
    result["states"] = (
        frame.select("State").unique().sort("State").collect(engine="streaming")["State"].to_list()
    )
    result["rtos"] = frame.select("State", "RTO").unique().collect(engine="streaming").height
    result["metric_rows"] = dict(
        frame.group_by("Metric").len().sort("Metric").collect(engine="streaming").iter_rows()
    )
    result["nulls"] = frame.null_count().collect(engine="streaming").row(0, named=True)
    return result


def validate_partition(source, path, decade):
    frame = pl.scan_parquet(path)
    if frame.collect_schema() != source.collect_schema() or frame.collect_schema() != pl.Schema(
        common.LEGACY_SCHEMA
    ):
        raise ValueError(f"Schema changed: {path}")
    summary = describe(frame)
    if not decade <= summary["first_year"] <= summary["last_year"] <= decade + 9:
        raise ValueError(f"Rows outside decade: {path}")
    if summary["negative_rows"] or summary["invalid_months"]:
        raise ValueError(f"Invalid values: {path}")
    expected = source.filter(pl.col("Year") // 10 * 10 == decade)
    summary.update(business_key_collision_rows=0, exact_duplicate_rows=0)
    for state in summary["states"]:
        left = expected.filter(pl.col("State") == state).collect(engine="streaming")
        right = frame.filter(pl.col("State") == state).collect(engine="streaming")
        if not left.equals(right):
            raise ValueError(f"Partition differs from source: {path}/{state}")
        equal, unordered = (pl.lit(True), pl.lit(False))
        for key in common.LEGACY_SORT_COLUMNS:
            previous = pl.col(key).shift(1)
            unordered = unordered | equal & (pl.col(key) < previous)
            equal = equal & (pl.col(key) == previous)
        collisions = equal.fill_null(False)
        checks = right.select(
            unordered.fill_null(False).any().alias("unordered"),
            collisions.sum().alias("collisions"),
        ).row(0, named=True)
        if checks["unordered"]:
            raise ValueError(f"Unsorted rows: {path}/{state}")
        summary["business_key_collision_rows"] += checks["collisions"]
        if checks["collisions"]:
            repeated = right.filter(collisions | collisions.shift(-1).fill_null(False))
            summary["exact_duplicate_rows"] += (
                repeated.group_by(right.columns).len().select((pl.col("len") - 1).sum()).item()
            )
    summary["signature"] = signature(frame)
    return summary


def split(dataset, debug):
    dataset, debug = (Path(dataset), Path(debug))
    debug.mkdir(parents=True, exist_ok=True)
    staged = debug / "staged"
    staged.mkdir(exist_ok=True)
    initial = debug / "source.json"
    snapshot = debug / "source.parquet"
    validation = debug / "validation.json"
    if validation.exists():
        previous = common.read_json(validation)
        if previous.get("status") == "validated":
            if all(
                (
                    (dataset.parent / name).exists()
                    and common.checksum(dataset.parent / name) == info["sha256"]
                    for name, info in previous["files"].items()
                )
            ):
                return previous
            raise ValueError("Dataset changed; use a fresh --debug-dir")
    if not initial.exists():
        paths = dataset_paths(dataset)
        if len(paths) == 1:
            os.link(dataset, snapshot)
        else:
            provenance = {
                p.name: {
                    key: value
                    for key, value in pl.read_parquet_metadata(p).items()
                    if key != "ARROW:schema"
                }
                for p in paths
            }
            sorted_sink(
                pl.scan_parquet(paths), snapshot, {"partition_sources": json.dumps(provenance)}
            )
        original = {p.name: common.checksum(p) for p in paths}
        common.write_json(
            initial,
            dict(
                source_sha256=common.checksum(snapshot),
                original_files=original,
                source_was_partitioned=len(paths) > 1,
            ),
        )
    origin = common.read_json(initial)
    if common.checksum(snapshot) != origin["source_sha256"]:
        raise ValueError("Source snapshot changed")
    source = pl.scan_parquet(snapshot)
    if source.collect_schema() != pl.Schema(common.LEGACY_SCHEMA):
        raise ValueError("Unexpected legacy schema")
    original_metadata = pl.read_parquet_metadata(snapshot)
    decades = (
        source.select((pl.col("Year") // 10 * 10).alias("decade"))
        .unique()
        .sort("decade")
        .collect(engine="streaming")["decade"]
        .to_list()
    )
    latest = max(decades)
    report = dict(
        status="preparing",
        source=str(snapshot),
        source_sha256=origin["source_sha256"],
        latest_decade=latest,
        schema={k: str(v) for k, v in common.LEGACY_SCHEMA.items()},
        source_signature=signature(source),
        partitions=[],
    )
    for decade in decades:
        destination = partition_path(dataset, decade, latest)
        target = staged / destination.name
        frame = source.filter(pl.col("Year") // 10 * 10 == decade)
        summary = describe(frame)
        metadata = {
            f"source_{key}": value
            for key, value in original_metadata.items()
            if key != "ARROW:schema"
        }
        metadata.update(
            schema_version="1",
            partitioning="decade",
            partition_base=dataset.name,
            partition_decade=str(decade),
            latest_decade=str(latest),
            source_snapshot_sha256=origin["source_sha256"],
            available_metrics=json.dumps(sorted(summary["metric_rows"])),
            partition_coverage=json.dumps(summary),
        )
        frame.sink_parquet(target, metadata=metadata, row_group_size=100000)
        summary = validate_partition(source, target, decade)
        summary.update(decade=decade, file=destination.name)
        report["partitions"].append(summary)
        common.write_json(debug / "validation.json", report)
        logging.info("%s validated: %s rows", destination.name, summary["rows"])
    combined = dict(
        rows=sum((p["signature"]["rows"] for p in report["partitions"])),
        content_hash=sum((p["signature"]["content_hash"] for p in report["partitions"])) % 2**64,
    )
    if combined != report["source_signature"]:
        raise ValueError("Decade partitions do not preserve the full source")
    if common.checksum(snapshot) != origin["source_sha256"]:
        raise ValueError("Source changed during partitioning")
    for part in report["partitions"]:
        (staged / part["file"]).replace(dataset.parent / part["file"])
    report["status"] = "parquet_published"
    common.write_json(debug / "validation.json", report)
    for part in report["partitions"]:
        path = dataset.parent / part["file"]
        target = staged / path.with_suffix(".csv.zip").name
        part["csv_sha256"] = write_archive(
            pl.scan_parquet(path), target, path.with_suffix(".csv").name
        )
        target.replace(path.with_suffix(".csv.zip"))
        common.write_json(debug / "validation.json", report)
    report["files"] = {}
    for part in report["partitions"]:
        path = dataset.parent / part["file"]
        for item in [path, path.with_suffix(".csv.zip")]:
            report["files"][item.name] = dict(
                sha256=common.checksum(item), bytes=item.stat().st_size
            )
    report.update(
        status="validated",
        combined_signature=combined,
        total_rows=combined["rows"],
        exact_rows_preserved=True,
        archives_match_parquet=True,
    )
    common.write_json(debug / "validation.json", report)
    return report


def publish_partitioned(generated, manifest_path, output, debug, first=None, last=None):
    """Route later refreshes to their existing decade files."""
    layout = pl.read_parquet_metadata(output)
    base = output.with_name(layout["partition_base"])
    latest = int(layout["latest_decade"])
    fresh = pl.scan_parquet(generated)
    coverage = json.loads(pl.read_parquet_metadata(generated)["coverage"])
    if not coverage["plan_complete"]:
        raise ValueError("Cannot publish incomplete collection")
    with Path(manifest_path).open() as stream:
        manifest = [json.loads(line) for line in stream]
    if len(manifest) != coverage["complete"]:
        raise ValueError("Incomplete publication provenance")

    def windows(record, decade):
        lower = max(f"{decade}-01-01", first.isoformat() if first else "0001-01-01")
        upper = min(f"{decade + 9}-12-31", last.isoformat() if last else "9999-12-31")
        return [
            [max(start, lower), min(end, upper)]
            for start, end in record.get(
                "replacement_periods", [[record["period_start"], record["period_end"]]]
            )
            if max(start, lower) <= min(end, upper)
        ]

    existing = dataset_paths(base)
    candidates = {
        int(pl.read_parquet_metadata(p).get("partition_decade", str(latest))) for p in existing
    }
    candidates.update(
        fresh.select((pl.col("Year") // 10 * 10).alias("decade"))
        .unique()
        .collect(engine="streaming")["decade"]
    )
    if max(candidates) > latest:
        raise ValueError(
            "New latest decade requires running split_decades.py with a fresh snapshot"
        )
    changed, reports = ([], [])
    for decade in sorted(candidates):
        selected = [
            {**record, "replacement_periods": periods}
            for record in manifest
            if (periods := windows(record, decade))
        ]
        if not selected:
            continue
        root = debug / "decades" / str(decade)
        root.mkdir(parents=True, exist_ok=True)
        path = partition_path(base, decade, latest)
        previous = root / "validation.json"
        if (
            previous.exists()
            and (saved := common.read_json(previous)).get("status") == "published"
            and all(
                (
                    (base.parent / name).exists() and common.checksum(base.parent / name) == digest
                    for name, digest in saved["files"].items()
                )
            )
        ):
            report = saved
        else:
            part = root / "generated.parquet"
            queries = root / "queries.jsonl"
            part_frame = fresh.filter(pl.col("Year").is_between(decade, decade + 9))
            periods = [period for record in selected for period in record["replacement_periods"]]
            part_coverage = {
                **coverage,
                "planned": len(selected),
                "complete": len(selected),
                "rows": part_frame.select(pl.len()).collect(engine="streaming").item(),
                "period_start": min((period[0] for period in periods)),
                "period_end": max((period[1] for period in periods)),
                "source_coverage": coverage,
            }
            part_frame.sink_parquet(
                part, metadata={"coverage": json.dumps(part_coverage)}, row_group_size=100000
            )
            with queries.open("w") as stream:
                for record in selected:
                    stream.write(json.dumps(record) + "\n")
            report = _publish(
                part,
                queries,
                path,
                root,
                first,
                last,
                extra_metadata=dict(
                    partitioning="decade",
                    partition_base=base.name,
                    partition_decade=str(decade),
                    latest_decade=str(latest),
                ),
            )
        changed.append(path)
        reports.append(report)
    export_stale_archives(base)
    files = dataset_paths(base)
    untouched = [p for p in files if p not in changed]
    signatures = [report["preserved"] for report in reports] + (
        [signature(pl.scan_parquet(untouched))] if untouched else []
    )
    report = dict(
        status="published",
        coverage=coverage,
        partitioning="decade",
        refreshed_metrics=sorted({metric for r in reports for metric in r["refreshed_metrics"]}),
        refreshed=signature(fresh),
        final=signature(pl.scan_parquet(files)),
        preserved=dict(
            rows=sum((s["rows"] for s in signatures)),
            content_hash=sum((s["content_hash"] for s in signatures)) % 2**64,
        ),
        files={
            p.name: common.checksum(p)
            for path in files
            for p in [path, path.with_suffix(".csv.zip")]
        },
        csv_sha256_by_file={
            p.with_suffix(".csv").name: r["csv_sha256"] for p, r in zip(changed, reports)
        },
        partitions=[str(p) for p in files],
        published_at=datetime.now(timezone.utc).isoformat(),
    )
    common.write_json(debug / "validation.json", report)
    return report


if __name__ == "__main__":
    raise SystemExit(main())
