"""Fetch resumable VAHAN registration, permit, revenue and transaction reports."""

import argparse
import common
import json
import logging
import math
import requests
import time
from pathlib import Path

# Fetch registration cross-tabs or monthly legacy dashboard metrics.

LOG = logging.getLogger(__name__)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    common.scope_arguments(parser)
    parser.add_argument(
        "--primary-only",
        action="store_true",
        help="Skip old-portal registration and permit fallbacks",
    )
    parser.add_argument(
        "--by-rto", action="store_true", help="Collect each RTO separately within selected states"
    )
    parser.add_argument(
        "--axes",
        nargs="+",
        default=None,
        help="Dimension pairs, or all; default: " + " ".join(common.DEFAULT_AXES),
    )
    parser.add_argument(
        "--split",
        nargs="+",
        default=[],
        help="Partition by selectable filters, or all (large cross-product)",
    )
    parser.add_argument("--filters", type=Path, help="JSON object of fixed source filter fields")
    parser.add_argument(
        "--delay", type=float, default=1, help="Minimum seconds between HTTP requests"
    )
    parser.add_argument("--attempts", type=int, default=3, help="CAPTCHA attempts per query, 1–5")
    parser.add_argument(
        "--limit", type=int, help="Attempt at most this many queries; repeat to resume"
    )
    parser.add_argument(
        "--refresh", action="store_true", help="Refetch successful queries and the catalogue"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover options and report query count without collecting reports",
    )
    parser.add_argument(
        "--max-source-gb",
        type=float,
        default=2.0,
        help="Yield for a parsing/cleanup checkpoint at this many GiB of source payloads (default: 2)",
    )
    parser.add_argument(
        "--legacy-batch-years",
        type=int,
        choices=range(1, 4),
        default=3,
        help="Years per ordinary legacy registration report; maker remains yearly",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        common.legacy_configure(args, fetching=True)
        if not args.legacy:
            args.axes = args.axes or common.DEFAULT_AXES
        if not math.isfinite(args.max_source_gb) or args.max_source_gb <= 0:
            raise ValueError("--max-source-gb must be a finite positive number")
        source_limit = max(1, int(args.max_source_gb * 1024**3))
        if not args.states or ("ALL" in args.states and args.states != ["ALL"]):
            raise ValueError("Choose --state KA (or --state ALL for every state)")
        if args.rtos and (len(args.states) != 1 or args.states == ["ALL"]):
            raise ValueError("--rto requires exactly one state")
        if args.limit is not None and args.limit < 1:
            raise ValueError("--limit must be positive")
        first, last = common.date_range(args, default=True)
        if args.legacy:
            common.legacy_validate_range(first, last)
        client = common.PublicReport(args.delay, args.attempts)
        args.raw_dir.mkdir(parents=True, exist_ok=True)
        if args.legacy:
            root = args.raw_dir / "responses"
            client.responses = common.Responses(
                root / str(time.time_ns()) if args.refresh else root
            )
        catalog_path = args.raw_dir / ("catalog-" + "-".join(sorted(set(args.states))) + ".json")
        if args.refresh or not catalog_path.exists():
            common.write_json(catalog_path, common.discover(client, args.states))
        catalog = common.legacy_source_catalog(client, common.read_json(catalog_path), args)
        common.write_json(catalog_path, catalog)
        plan = common.make_plan(catalog, args, first, last)
        print(
            f"{plan['query_count']:,} queries; {plan['grain']} source windows, {plan['start']} through {plan['end']}",
            flush=True,
        )
        if args.dry_run:
            return 0
        common.write_json(args.raw_dir / "plans" / f"{plan['plan_id']}.json", plan)
        attempted = complete = failed = consecutive = 0
        source_bytes = common.source_payload_bytes(args.raw_dir / "queries")
        checkpoint_reason = "plan_complete"
        for job in common.jobs(plan):
            directory = common.query_directory(args.raw_dir, job["query_id"])
            if not args.refresh and common.valid_raw(directory):
                complete += 1
                continue
            if source_bytes >= source_limit:
                checkpoint_reason = "source_size_limit"
                LOG.info(
                    "Source payloads reached %.2f GiB; yielding for a parsing/cleanup checkpoint",
                    source_bytes / 1024**3,
                )
                break
            if args.limit is not None and attempted >= args.limit:
                checkpoint_reason = "report_limit"
                break
            attempted += 1
            source_before = common.source_payload_bytes(directory)
            try:
                metadata = common.collect_job(client, job, plan["available_axes"], directory)
                if args.legacy:
                    common.cache_compress(directory)
                complete += 1
                consecutive = 0
                LOG.info(
                    "%s/%s %s..%s %s × %s: %s registrations",
                    job["state"],
                    job["rto"] or "ALL",
                    job["period_start"],
                    job["period_end"],
                    job["parameters"]["yAxis"],
                    job["parameters"]["xAxis"],
                    metadata["count_sum"],
                )
            except (ValueError, RuntimeError, OSError, requests.RequestException) as error:
                checkpoint_reason = "report_failure"
                failed += 1
                consecutive += 1
                LOG.error(
                    "%s/%s %s: %s", job["state"], job["rto"] or "ALL", job["period_start"], error
                )
                response = getattr(error, "response", None)
                if consecutive >= 5 or (
                    response is not None and response.status_code in (429, 503)
                ):
                    LOG.error("Stopping after repeated failures or server throttling")
                    break
            finally:
                source_bytes += common.source_payload_bytes(directory) - source_before
        coverage = dict(
            source_payload_bytes=source_bytes,
            source_limit_bytes=source_limit,
            checkpoint_reason=checkpoint_reason,
            plan_id=plan["plan_id"],
            planned=plan["query_count"],
            complete=complete,
            attempted=attempted,
            failed=failed,
            pending=plan["query_count"] - complete - failed,
        )
        common.write_json(args.raw_dir / "coverage.json", coverage)
        print(json.dumps(coverage, indent=2))
        return 2 if failed else 0
    except (ValueError, RuntimeError, OSError, requests.RequestException) as error:
        LOG.error("%s", error)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
