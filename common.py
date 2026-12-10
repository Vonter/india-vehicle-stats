"""VAHAN clients, source validation, query planning and monthly metric helpers."""

import argparse
import calendar
import errno
import gzip
import hashlib
import io
import itertools
import json
import logging
import math
import os
import polars as pl
import random
import re
import requests
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from PIL import Image, ImageOps
from bs4 import BeautifulSoup
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin

# Shared VAHAN report client, validation and date-window planning.

BASE = "https://analytics.parivahan.gov.in"
URL = BASE + "/analytics/vahanpublicreport"
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
LOGGER = logging.getLogger(__name__)


def require_space(path):
    if shutil.disk_usage(path).free < 1000000000:
        raise OSError(errno.ENOSPC, "Less than 1 GB free; verified checkpoints retained")


AXES = dict(
    zip(
        (
            "category",
            "group",
            "class",
            "type",
            "norms",
            "fuel",
            "maker",
            "state",
            "rto",
            "manufacturing",
            "fiscal",
            "last5fiscal",
            "year",
            "month",
            "owner",
            "total",
        ),
        (
            "vehicleCategoryDescription",
            "vehicleCategoryGroup",
            "vehicleClass",
            "vehicleType",
            "vehiclePollutionNorm",
            "vehicleFuel",
            "vehicleMakerName",
            "stateCode",
            "rtoName",
            "vehicleManufecturingYear",
            "financialYear",
            "last5FinancialYear",
            "calendarYear",
            "monthWise",
            "vehicleOwnerType",
            "Total Consolidated",
        ),
    )
)
FILTERS = {
    "category": "vehicleSubCategories",
    "group": "vehicleCategoryGroup",
    "class": "vehicleClasses",
    "type": "vehicleType",
    "norms": "vehicleEmissions",
    "fuel": "vehicleFuels",
    "owner": "vehicleOwnerType",
    "status": "vehicleStatus",
    "archive": "archivedFlags",
    "ev": "evType",
}


def count_value(value):
    text = value.replace(",", "").replace("\xa0", "").strip()
    if not text:
        return None
    if not text.isdigit():
        raise ValueError(f"Not a nonnegative integer count: {value!r}")
    return int(text)


def parse_table(html):
    """Normalize explicit cells and verify row, column and grand totals."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id="reportResultTable")
    if table is None:
        raise ValueError("No reportResultTable (maker reports use a separate JSON feed)")
    rows = [
        [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
        for row in table.find_all("tr")
    ]
    if len(rows) < 2 or len(rows[0]) < 2:
        raise ValueError("Report table has no count columns")
    width = len(rows[0])
    if any((len(row) != width for row in rows)):
        raise ValueError("Report table rows have inconsistent widths")
    headers = rows[0]
    if len(set(headers[1:])) != len(headers[1:]):
        raise ValueError("Duplicate column labels in report")
    has_total_column = headers[-1].lower() == "total"
    consolidated = width == 2 and has_total_column
    end = width - 1 if has_total_column and (not consolidated) else width
    total_row = rows[-1] if rows[-1][0].lower() == "total" else None
    data_rows = rows[1:-1] if total_row else rows[1:]
    if len({row[0] for row in data_rows}) != len(data_rows):
        raise ValueError("Duplicate row labels in report")
    cells = []
    for row in data_rows:
        values = [count_value(value) for value in row[1:end]]
        if has_total_column and (not consolidated) and (None not in values):
            if sum(values) != count_value(row[-1]):
                raise ValueError(f"Row total does not reconcile: {row[0]}")
        for index, value in enumerate(values, 1):
            cells.append(
                {
                    "row_name": row[0],
                    "column_name": None if consolidated else headers[index],
                    "count": value,
                }
            )
    if total_row:
        for index in range(1, end):
            values = [count_value(row[index]) for row in data_rows]
            if None not in values and sum(values) != count_value(total_row[index]):
                raise ValueError(f"Column total does not reconcile: {headers[index]}")
    total = sum((c["count"] for c in cells if c["count"] is not None))
    if total_row and has_total_column and all((c["count"] is not None for c in cells)):
        if total != count_value(total_row[-1]):
            raise ValueError("Grand total does not reconcile")
    return {
        "headers": headers,
        "rows": rows[1:],
        "cells": cells,
        "row_count": len(data_rows),
        "column_count": end - 1,
        "total": total,
        "complete": all((c["count"] is not None for c in cells)),
        "reported_grand_total": (
            count_value(total_row[-1]) if total_row and has_total_column else None
        ),
    }


def parse_maker_rows(rows):
    """Normalize explicit JSON cells without inventing absent zero combinations."""
    cells = []
    for maker, columns in rows.items():
        if not isinstance(columns, dict):
            raise ValueError("Maker row must map column labels to integer counts")
        for column, count in columns.items():
            if type(count) is not int or count < 0:
                raise ValueError("Maker count must be a nonnegative integer")
            cells.append({"row_name": maker, "column_name": column, "count": count})
    return cells


def solve_captcha(image_bytes):
    """Vote across three local Tesseract views of the session CAPTCHA."""
    if not shutil.which("tesseract"):
        raise RuntimeError("Install the tesseract executable before collecting reports")
    original = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    grey = ImageOps.grayscale(original)
    enlarged = grey.resize((grey.width * 3, grey.height * 3), Image.Resampling.LANCZOS)
    binary = enlarged.point(lambda value: 255 if value > 170 else 0)
    guesses = []
    for view in (original, enlarged, binary):
        buffer = io.BytesIO()
        ImageOps.expand(view, border=12, fill="white").save(buffer, format="PNG")
        result = subprocess.run(
            [
                "tesseract",
                "stdin",
                "stdout",
                "--psm",
                "7",
                "-l",
                "eng",
                "-c",
                "tessedit_char_whitelist=" + ALPHABET,
                "-c",
                "load_system_dawg=0",
                "-c",
                "load_freq_dawg=0",
            ],
            input=buffer.getvalue(),
            capture_output=True,
            check=True,
            timeout=20,
        )
        guess = re.sub("\\s+", "", result.stdout.decode()).strip()
        if re.fullmatch("[A-Za-z0-9]{6}", guess):
            guesses.append(guess)
    if not guesses:
        raise ValueError("OCR did not produce a six-character CAPTCHA")
    return Counter(guesses).most_common(1)[0][0]


def form_fields(html):
    """Read successful default controls, including Spring multiselect markers."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id="vahanPublicForm")
    if form is None:
        raise RuntimeError("Response has no public report form")
    fields = {}
    for element in form.select("input[name], select[name]"):
        name = element["name"]
        if element.has_attr("disabled"):
            continue
        if element.name == "select":
            options = element.find_all("option")
            selected = [o.get("value", o.get_text()) for o in options if o.has_attr("selected")]
            if not selected and (not element.has_attr("multiple")) and options:
                selected = [options[0].get("value", options[0].get_text())]
            fields[name] = selected if element.has_attr("multiple") else (selected or [""])[-1]
        elif element.get("type") not in {"submit", "button", "file"}:
            if element.get("type") in {"checkbox", "radio"} and (not element.has_attr("checked")):
                continue
            fields[name] = element.get("value", "")
    if not fields.get("_csrf"):
        raise RuntimeError("Report form has no CSRF token")
    return fields


def sanitize_html(html):

    def redact(match):
        tag = match.group(0)
        if re.search("\\bname=[\"']_csrf[\"']", tag):
            return re.sub("(\\bvalue=[\"'])[^\"']*", "\\1[REDACTED]", tag)
        return tag

    return re.sub("<input\\b[^>]*>", redact, html)


NETWORK_ATTEMPTS = 4


def transient_portal_error(error):
    if isinstance(error, requests.exceptions.SSLError):
        return False
    response = getattr(error, "response", None)
    return isinstance(error, (requests.Timeout, requests.ConnectionError)) or (
        response is not None and response.status_code in {429, 500, 502, 503, 504}
    )


def portal_backoff(error, retry):
    """Exponential backoff with jitter, honoring a longer Retry-After value."""
    delay = min(60, 5 * 2**retry) + random.uniform(0, 1)
    response = getattr(error, "response", None)
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                seconds = (
                    parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)
                ).total_seconds()
            except (ValueError, TypeError, OverflowError):
                seconds = 0
        delay = max(delay, seconds)
    return delay


class PublicReport:

    def __init__(self, delay=1.0, attempts=3):
        if delay < 0 or not 1 <= attempts <= 5:
            raise ValueError("delay must be nonnegative and attempts must be 1–5")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0", "Referer": URL})
        self.delay = delay
        self.attempts = attempts
        self.last_request = 0
        self.stats = {
            "requests": 0,
            "network_retries": 0,
            "captcha_attempts": 0,
            "captcha_rejections": 0,
            "ocr_failures": 0,
        }

    def request(self, method, path, **kwargs):
        submission = method.upper() == "POST" and path == "/analytics/vahanpublicreport"
        attempts = 1 if submission else NETWORK_ATTEMPTS
        for attempt in range(attempts):
            time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
            try:
                self.stats["requests"] += 1
                response = self.session.request(
                    method,
                    path if path.startswith("https://") else BASE + path,
                    timeout=120,
                    **kwargs,
                )
                response.raise_for_status()
                return response
            except requests.RequestException as error:
                if not transient_portal_error(error):
                    raise
                if submission:
                    error.restart_report_query = True
                    raise
                if attempt == attempts - 1:
                    raise
                wait = portal_backoff(error, attempt)
                self.stats["network_retries"] += 1
                LOGGER.warning(
                    "Transient portal error; retrying %s %s in %.1fs (%s/%s)",
                    method,
                    path,
                    wait,
                    attempt + 2,
                    attempts,
                )
                time.sleep(wait)
            finally:
                self.last_request = time.monotonic()

    def query(self, parameters):
        for attempt in range(NETWORK_ATTEMPTS):
            try:
                return self._query_once(parameters)
            except requests.RequestException as error:
                if (
                    not getattr(error, "restart_report_query", False)
                    or attempt == NETWORK_ATTEMPTS - 1
                ):
                    raise
                wait = portal_backoff(error, attempt)
                self.stats["network_retries"] += 1
                LOGGER.warning(
                    "Report submission interrupted; restarting with a fresh form in %.1fs", wait
                )
                time.sleep(wait)

    def _query_once(self, parameters):
        """Submit one report, refreshing CAPTCHA only on explicit rejection."""
        html = self.request("GET", "/analytics/vahanpublicreport").text
        fields = form_fields(html)
        fields.update(parameters)
        if fields.get("vehicleMakers") and "selectedMakersCsv" not in parameters:
            makers = fields["vehicleMakers"]
            fields["selectedMakersCsv"] = ",".join(makers if isinstance(makers, list) else [makers])
        for attempt in range(1, self.attempts + 1):
            challenge = self.request(
                "GET", "/analytics/captcha-gen", params={"_ts": int(time.time() * 1000)}
            ).content
            self.stats["captcha_attempts"] += 1
            try:
                fields["captcha"] = solve_captcha(challenge)
            except ValueError:
                self.stats["ocr_failures"] += 1
                LOGGER.info("CAPTCHA OCR could not read attempt %d", attempt)
                continue
            response = self.request("POST", "/analytics/vahanpublicreport", data=fields)
            soup = BeautifulSoup(response.text, "html.parser")
            error = soup.select_one("#captchaMsg")
            if error and error.get_text(strip=True):
                self.stats["captcha_rejections"] += 1
                LOGGER.info(
                    "CAPTCHA rejected on attempt %d: %s", attempt, error.get_text(strip=True)
                )
                fields["_csrf"] = form_fields(response.text)["_csrf"]
                continue
            return (
                response.text,
                {k: v for k, v in fields.items() if k not in {"_csrf", "captcha"}},
            )
        raise RuntimeError(f"CAPTCHA unsuccessful after {self.attempts} attempts")

    def maker_pages(self, html, parameters, max_pages=400):
        """Follow verified-session cursors and check maker export completeness."""
        if not 1 <= max_pages <= 400:
            raise ValueError("max_pages must be 1–400, matching the portal export bound")
        if not BeautifulSoup(html, "html.parser").find(id="makerPagedReportTable"):
            raise ValueError("Response is not a verified maker report")
        fields = form_fields(html)
        fields.update(parameters)
        fields.pop("captcha", None)
        fields["pageSize"] = "25"
        index = self.request(
            "POST", "/analytics/vahanpublicreport/maker-page-index", data=fields
        ).json()
        if index.get("truncated"):
            raise RuntimeError("Maker index is truncated; narrow the query")
        pages, rows, cursor, seen_cursors = ([], {}, "", set())
        repeated_boundaries = 0
        for _ in range(max_pages):
            fields["afterMaker"] = cursor
            payload = self.request(
                "POST", "/analytics/vahanpublicreport/maker-report-page", data=fields
            ).json()
            if not isinstance(payload.get("rows"), dict):
                raise RuntimeError(f"Invalid maker page response: {payload.get('message', '')}")
            overlap = rows.keys() & payload["rows"].keys()
            if overlap:
                if overlap != {cursor} or rows[cursor] != payload["rows"][cursor]:
                    raise RuntimeError("Conflicting or non-boundary maker overlap")
                repeated_boundaries += 1
                LOGGER.warning("Ignoring identical repeated maker cursor boundary")
            rows.update(payload["rows"])
            pages.append(payload)
            if not payload.get("hasMore"):
                if len(rows) != index.get("totalMakers"):
                    raise RuntimeError("Fetched maker count does not match the page index")
                return {
                    "index": index,
                    "pages": pages,
                    "rows": rows,
                    "complete": True,
                    "repeated_boundaries": repeated_boundaries,
                }
            next_cursor = payload.get("nextAfterMaker")
            if not next_cursor or next_cursor in seen_cursors:
                raise RuntimeError("Missing or repeated maker cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise RuntimeError("Maker export exceeds page limit; narrow the query")


def collect(client, parameters, directory):
    """Save one attempt, accepting completeness only after parsing every page/cell."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    metadata = {
        "source_url": URL,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "parameters": parameters,
        "complete": False,
    }
    if int(parameters["fromYear"]) < 1970:
        metadata["quality_flags"] = ["source_dates_before_ui_range"]
    for name in ("report.html", "maker-pages.json", "table.json", "cells.json", "cells.json.gz"):
        (directory / name).unlink(missing_ok=True)
    try:
        html, submitted = client.query(parameters)
        safe_html = sanitize_html(html)
        (directory / "report.html").write_text(safe_html)
        metadata.update(
            parameters=submitted, html_sha256=hashlib.sha256(safe_html.encode()).hexdigest()
        )
        if BeautifulSoup(html, "html.parser").find(id="makerPagedReportTable"):
            result = client.maker_pages(html, submitted)
            cells = parse_maker_rows(result["rows"])
            filename, kind = ("maker-pages.json", "maker_json")
        else:
            result = parse_table(html)
            if not result["complete"]:
                raise ValueError("Report contains missing counts")
            cells = result["cells"]
            filename, kind = ("table.json", "validated_html_table")
        (directory / filename).write_text(json.dumps(result) + "\n")
        content = json.dumps(cells) + "\n"
        (directory / "cells.json").write_text(content)
        metadata.update(
            complete=True,
            result_type=kind,
            maker_repeated_boundaries=result.get("repeated_boundaries", 0),
            cell_count=len(cells),
            count_sum=sum((cell["count"] for cell in cells)),
            cells_sha256=hashlib.sha256(content.encode()).hexdigest(),
        )
        return metadata
    except Exception as error:
        metadata["error"] = str(error)
        raise
    finally:
        metadata["stats"] = dict(client.stats)
        (directory / "query.json").write_text(json.dumps(metadata, indent=2) + "\n")


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def discover(client, states):
    html = client.request("GET", "/analytics/vahanpublicreport").text
    soup = BeautifulSoup(html, "html.parser")
    options = {
        s["name"]: [
            {"value": o.get("value", ""), "label": o.get("label") or o.get_text(strip=True)}
            for o in s.find_all("option")
            if o.get("value")
        ]
        for s in soup.select("select[name]")
    }
    selected = (
        [o["value"] for o in options["stateMultiple"]] if states == ["ALL"] else sorted(set(states))
    )
    if set(selected) - {o["value"] for o in options["stateMultiple"]}:
        raise ValueError("Unknown state code in --states")
    script = "\n".join((s.get_text() for s in soup.find_all("script") if not s.get("src")))
    script = re.sub("/\\*.*?\\*/|//[^\\n]*", "", script, flags=re.S)
    pairings = {}
    for row in soup.select("#yAxis option[value]"):
        value = row["value"]
        if not value:
            continue
        match = re.search(
            "yAxisValue === '" + re.escape(value) + "'.*?options = \\[(.*?)\\];", script, re.S
        )
        if not match:
            raise ValueError(f"Cannot discover column choices for {value}; source form changed")
        pairings[value] = list(dict.fromkeys(re.findall('value:\\s*"([^"]+)"', match[1])))
    if not pairings:
        raise ValueError("No axis pairs found")
    rtos = {
        state: client.request("GET", "/analytics/json_rtos", params={"stateCode": state}).json()
        for state in selected
    }
    for state, rows in rtos.items():
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"No RTO catalogue for {state}; refusing incomplete discovery")
        if any((r.get("stateCode") != state or "rtoCode" not in r for r in rows)):
            raise ValueError(f"Invalid RTO catalogue for {state}")
    return {
        "version": 1,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "options": options,
        "axes": pairings,
        "rtos": rtos,
    }


def partitions(plan, pair):
    return {key: values for key, values in plan["split"].items() if AXES.get(key) not in pair}


def year_windows(start, end, width=1):
    first, stop = (date.fromisoformat(start), date.fromisoformat(end))
    while first <= stop:
        last = min(date(first.year + width - 1, 12, 31), stop)
        yield (first, last)
        first = last + timedelta(days=1)


def jobs(plan):
    if plan.get("index_prune"):
        yield from history_prune_empty_jobs(plan)
        return
    if "old_scopes" in plan:
        extras = plan["old_scopes"]
        plan = {k: v for k, v in plan.items() if k != "old_scopes"}
        for kind, scopes in extras.items():
            subset = {**plan, "scopes": scopes, "axes": [], "dashboard": [kind]}
            yield from _jobs(
                subset, [(date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"]))]
            )
    if "financial_scopes" in plan:
        scopes = plan["financial_scopes"]
        plan = {k: v for k, v in plan.items() if k != "financial_scopes"}
        windows = (
            [(date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"]))]
            if plan.get("old_ranges")
            else None
        )
        yield from _jobs(
            {**plan, "scopes": scopes, "axes": [], "dashboard": ["financials"]}, windows
        )
        plan = {**plan, "dashboard": [m for m in plan.get("dashboard", []) if m != "financials"]}
    width = plan.get("legacy_batch_years", 1)
    if width == 1:
        yield from _jobs(plan)
        return
    ordinary = [pair for pair in plan["axes"] if pair[0] != AXES["maker"]]
    makers = [pair for pair in plan["axes"] if pair[0] == AXES["maker"]]
    for first, last in year_windows(plan["start"], plan["end"], width):
        for scope in plan["scopes"]:
            subset = {**plan, "scopes": [scope], "dashboard": []}
            yield from _jobs({**subset, "axes": ordinary}, [(first, last)])
            yield from _jobs({**subset, "axes": makers}, year_windows(str(first), str(last)))
    if plan.get("dashboard"):
        yield from _jobs({**plan, "axes": []})


def _jobs(plan, windows=None):
    for first, last in windows or periods(plan["start"], plan["end"], plan["grain"]):
        for scope in plan["scopes"]:
            for pair in plan["axes"]:
                split = partitions(plan, pair)
                for values in itertools.product(*split.values()):
                    params = {
                        "stateMultiple": [scope["state"]],
                        "rtoCodeMultiple": [scope["rto"]] if scope["rto"] else [],
                        "fromYear": str(first.year),
                        "toYear": str(last.year),
                        "yAxis": pair[0],
                        "xAxis": pair[1],
                        "archivedFlags": plan["archive_flags"],
                        "fitnessCheck": "0",
                        "delhiNcr": "0",
                        **plan["filters"],
                    }
                    params.update(
                        {
                            FILTERS[key]: value if key == "type" else [value]
                            for key, value in zip(split, values)
                        }
                    )
                    closed_year = (
                        first.month == first.day == 1 and last.month == 12 and (last.day == 31)
                    )
                    calendar_ytd = (
                        first.month == first.day == 1
                        and plan.get("calendar_year_to_date") == last.isoformat()
                    )
                    params["timePeriod"] = "0" if closed_year or calendar_ytd else "9"
                    if not (closed_year or calendar_ytd):
                        params.update(
                            fromDate=first.strftime("%d %b %Y"), toDate=last.strftime("%d %b %Y")
                        )
                    job = {
                        "parameters": params,
                        "period_start": first.isoformat(),
                        "period_end": last.isoformat(),
                        "grain": plan["grain"],
                        **scope,
                    }
                    if plan.get("legacy"):
                        job["legacy"] = True
                    job["query_id"] = fingerprint(
                        {
                            k: v
                            for k, v in job.items()
                            if k not in {"rto_name", "baseline_start_year"}
                        }
                    )
                    yield job
            for measure in plan.get("dashboard", []):
                if (
                    measure in plan.get("dashboard_years", {})
                    and first.year not in plan["dashboard_years"][measure]
                ):
                    continue
                job = dict(
                    parameters={"yAxis": measure, "xAxis": AXES["month"]},
                    source=(
                        "old_dashboard"
                        if measure in {"financials", "old_registrations", "old_permits"}
                        else "dashboard"
                    ),
                    measure={"old_registrations": "registrations", "old_permits": "permits"}.get(
                        measure, measure
                    ),
                    legacy=True,
                    period_start=first.isoformat(),
                    period_end=last.isoformat(),
                    grain=plan["grain"],
                    **scope,
                )
                if job["source"] == "old_dashboard" and first.year != last.year:
                    job["range"] = True
                if measure in plan.get("old_years_control", {}).get("old_years", {}):
                    job["year_index"] = plan["old_years_control"]
                job["query_id"] = fingerprint(
                    {k: v for k, v in job.items() if k not in {"rto_name", "baseline_start_year"}}
                )
                yield job


@lru_cache(maxsize=4)
def snapshot_archive(path, modified):
    return zipfile.ZipFile(path)


def snapshot_bytes(path):
    path = Path(path)
    candidates = [path] if path.suffix == ".gz" else [path, path.with_suffix(path.suffix + ".gz")]
    for candidate in candidates:
        if candidate.exists():
            data = candidate.read_bytes()
            return gzip.decompress(data) if candidate.suffix == ".gz" else data
    root = next((p for p in path.parents if p.name == "queries"), None)
    archive = root.parent / "queries.zip" if root else None
    if archive and archive.exists():
        source = snapshot_archive(archive, archive.stat().st_mtime_ns)
        for candidate in candidates:
            try:
                data = source.read(candidate.relative_to(root.parent).as_posix())
                return gzip.decompress(data) if candidate.suffix == ".gz" else data
            except KeyError:
                continue
    raise FileNotFoundError(path)


def read_json(path):
    return json.loads(snapshot_bytes(path))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def valid_raw(directory):
    try:
        meta = read_json(directory / "query.json")
        if meta.get("source") == "old_dashboard" and meta.get("normalization_version") not in (
            1,
            2,
        ):
            return False
        if meta.get("source") == "old_dashboard" and "year_not_advertised" in meta.get(
            "quality_flags", []
        ):
            return False
        if meta.get("source") == "dashboard" or "/publicdashboard/" in meta.get("source_url", ""):
            if meta.get("normalization_version") != DASHBOARD_VERSION:
                return False
        return (
            meta["complete"]
            and hashlib.sha256(snapshot_bytes(directory / "cells.json")).hexdigest()
            == meta["cells_sha256"]
        )
    except (OSError, EOFError, ValueError, KeyError, zipfile.BadZipFile, zlib.error):
        return False


SOURCE_PAYLOAD_NAMES = {
    "report.html",
    "report.html.gz",
    "table.json",
    "maker-pages.json",
    "dashboard.json",
    "financials.json",
}


def source_payload_bytes(directory):
    """Count downloaded payloads, excluding retained normalized resume data."""
    size = 0
    for root, _, files in os.walk(directory):
        for name in SOURCE_PAYLOAD_NAMES.intersection(files):
            try:
                size += (Path(root) / name).stat().st_size
            except FileNotFoundError:
                pass
    return size


def prune_processed_sources(raw_dir, manifest_path):
    """Delete downloaded payloads only for the exact published query snapshot.

    Retain checksum-verified normalized cells and query metadata for incremental
    parsing. Unprocessed, failed, changed or corrupted snapshots keep their files.
    """
    removed, freed = (0, 0)
    with Path(manifest_path).open() as manifest:
        for line in manifest:
            query = json.loads(line)
            query_id = query["query_id"]
            if not re.fullmatch("[0-9a-f]{64}", query_id):
                raise ValueError("Invalid published query identity")
            result = prune_snapshot(query_directory(raw_dir, query_id), query)
            removed += result["files_removed"]
            freed += result["bytes_freed"]
    return {"files_removed": removed, "bytes_freed": freed}


def prune_snapshot(directory, expected):
    """Retain verified cells and provenance while discarding their redundant payloads."""
    removed = freed = 0
    if valid_raw(directory):
        actual = read_json(directory / "query.json")
        if all(
            (actual.get(k) == expected.get(k) for k in ("fetched_at", "cell_count", "count_sum"))
        ):
            for root in (directory, directory / "fallback"):
                for name in SOURCE_PAYLOAD_NAMES:
                    path = root / name
                    if path.is_file():
                        freed += path.stat().st_size
                        path.unlink()
                        removed += 1
    return dict(files_removed=removed, bytes_freed=freed)


def collect_job(client, job, available_axes, directory):
    """Recover broken HTML through one equivalent source pivot, retaining provenance."""
    if job.get("source") == "old_dashboard":
        return old_dashboard_collect(client, job, directory)
    if job.get("source") == "dashboard":
        return dashboard_collect(client, job, directory)
    params = job["parameters"]
    try:
        return collect(client, params, directory)
    except ValueError as original:
        row, column = (params["yAxis"], params["xAxis"])
        if row in available_axes.get(column, []):
            alternative, operation = ({"yAxis": column, "xAxis": row}, "transpose")
        elif column == "Total Consolidated":
            choices = available_axes.get(row, [])
            alternate = next(
                (x for x in ("monthWise", "vehicleClass", "vehicleFuel") if x in choices), None
            )
            if alternate is None:
                raise
            alternative, operation = ({"xAxis": alternate}, "row_totals")
        else:
            raise
        metadata = read_json(directory / "query.json")
        result = collect(client, {**params, **alternative}, directory / "fallback")
        cells = read_json(directory / "fallback" / "cells.json")
        if operation == "transpose":
            cells = [
                {"row_name": c["column_name"], "column_name": c["row_name"], "count": c["count"]}
                for c in cells
            ]
        else:
            totals = defaultdict(int)
            for cell in cells:
                totals[cell["row_name"]] += cell["count"]
            cells = [
                {"row_name": name, "column_name": None, "count": count}
                for name, count in totals.items()
            ]
        content = json.dumps(cells) + "\n"
        (directory / "cells.json").write_text(content)
        metadata.update(
            complete=True,
            result_type="derived",
            transformation=operation,
            source_directory="fallback",
            primary_error=str(original),
            fetched_at=result["fetched_at"],
            cell_count=len(cells),
            count_sum=sum((c["count"] for c in cells)),
            stats=result["stats"],
            cells_sha256=hashlib.sha256(content.encode()).hexdigest(),
        )
        metadata.pop("error", None)
        write_json(directory / "query.json", metadata)
        return metadata


DEFAULT_AXES = ["maker:fuel", "class:owner", "category:norms", "group:type"]
GRAINS = {
    "daily": "day",
    "weekly": "week",
    "monthly": "month",
    "yearly": "year",
    "day": "day",
    "week": "week",
    "month": "month",
    "year": "year",
}


def grain(value):
    try:
        return GRAINS[value]
    except KeyError:
        raise argparse.ArgumentTypeError("Use daily, weekly, monthly or yearly") from None


def scope_arguments(parser):
    parser.add_argument("--state", "--states", nargs="+", dest="states", type=str.upper)
    parser.add_argument(
        "--rto",
        "--rtos",
        nargs="+",
        dest="rtos",
        type=lambda value: str(int(value)),
        help="Office numbers within one state",
    )
    parser.add_argument("--year", type=int)
    parser.add_argument("--month", type=int)
    parser.add_argument("--day", type=int, help="Day of month; requires --year and --month")
    parser.add_argument("--date", type=date.fromisoformat, help="Single date, YYYY-MM-DD")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--legacy", action="store_true", help="Generate monthly legacy metrics")
    parser.add_argument(
        "--legacy-measures",
        nargs="+",
        choices=["all", "registrations", "permits", "receipts", "transactions", "financials"],
        help="Legacy metric families; default: all",
    )
    parser.add_argument("--grain", type=grain, help="Default: daily; monthly with --legacy")
    parser.add_argument(
        "--raw-dir", type=Path, help="Default: raw/portal; raw/portal-legacy with --legacy"
    )


def date_range(args, default=False):
    """Resolve a single day, calendar selection or inclusive explicit range."""
    if (
        args.month is not None
        and (not 1 <= args.month <= 12)
        or (args.day is not None and (not 1 <= args.day <= 31))
    ):
        raise ValueError("Month must be 1–12 and day must be 1–31")
    today = datetime.now().astimezone(timezone(timedelta(hours=5, minutes=30))).date()
    calendar_selection = any((v is not None for v in (args.year, args.month, args.day)))
    if sum((bool(args.date), bool(args.start or args.end), calendar_selection)) > 1:
        raise ValueError("Use either --date, --start/--end or --year/--month/--day")
    if (
        args.month is not None
        and args.year is None
        or (args.day is not None and args.month is None)
    ):
        raise ValueError("--month requires --year; --day requires --month")
    if args.date:
        first = last = args.date
    elif args.start or args.end:
        first, last = (args.start or args.end, args.end or args.start)
    elif args.year is not None:
        first = date(args.year, args.month or 1, args.day or 1)
        last = date(
            args.year,
            args.month or 12,
            args.day or calendar.monthrange(args.year, args.month or 12)[1],
        )
        last = min(last, today)
    elif default:
        first = last = today - timedelta(days=1)
    else:
        return (None, None)
    if first > last or first.year < 1600 or last > today:
        raise ValueError("Choose an ordered range from 1600 through today (India time)")
    return (first, last)


def periods(start, end, grain):
    """Calendar buckets clipped to inclusive bounds; weeks start Monday."""
    current, stop = (date.fromisoformat(start), date.fromisoformat(end))
    while current <= stop:
        if grain == "day":
            last = current
        elif grain == "week":
            last = current + timedelta(days=6 - current.weekday())
        elif grain == "month":
            last = date(
                current.year, current.month, calendar.monthrange(current.year, current.month)[1]
            )
        else:
            last = date(current.year, 12, 31)
        yield (current, min(last, stop))
        current = last + timedelta(days=1)


def make_plan(catalog, args, first, last):
    legacy = getattr(args, "legacy", False)
    if legacy:
        legacy_validate_range(first, last)
        today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        first, last = (date(first.year, 1, 1), min(date(last.year, 12, 31), today))
    valid = catalog["axes"]
    pairs = (
        [(r, c) for r, cols in valid.items() for c in cols]
        if args.axes == ["all"]
        else [tuple((AXES.get(v, v) for v in pair.split(":"))) for pair in args.axes]
    )
    if any((len(p) != 2 or p[1] not in valid.get(p[0], []) for p in pairs)):
        raise ValueError("Unsupported axis pair; inspect catalog-*.json in the raw directory")
    splits = list(FILTERS) if args.split == ["all"] else sorted(set(args.split))
    if set(splits) - FILTERS.keys():
        raise ValueError(f"--split accepts {', '.join(FILTERS)}, all")
    filters = read_json(args.filters) if args.filters else {}
    if not isinstance(filters, dict):
        raise ValueError("Filters JSON must be an object")
    for key, value in filters.items():
        if isinstance(value, list):
            if any((not isinstance(v, str) for v in value)):
                raise ValueError("Filter selections must be strings")
            filters[key] = sorted(set(value))
        elif isinstance(value, int):
            if key not in {"fitnessCheck", "delhiNcr"} or value not in (0, 1):
                raise ValueError("Only fitnessCheck/delhiNcr accept numeric 0/1 flags")
        elif not isinstance(value, str):
            raise ValueError("Filter values must be strings, string lists or numeric flags")
    for key, value in filters.items():
        if key in catalog["options"]:
            choices = {o["value"] for o in catalog["options"][key]}
            selected = value if isinstance(value, list) else [str(value)]
            if choices and set(selected) - choices:
                raise ValueError(f"Unknown value in filter {key}")
    allowed = set(FILTERS.values()) | {
        "vehicleMakers",
        "selectedMakersCsv",
        "fitnessCheck",
        "delhiNcr",
    }
    if set(filters) - allowed or any((FILTERS[k] in filters for k in splits)):
        raise ValueError("Filters must use documented fields and cannot also be split")
    if args.rtos and len(catalog["rtos"]) != 1:
        raise ValueError("--rto requires exactly one state")
    scopes = []
    for state, offices in sorted(catalog["rtos"].items()):
        selected = {int(r) for r in args.rtos} if args.rtos else None
        known = offices + (
            catalog.get("old_rtos", {}).get(state, [])
            + catalog.get("financial_rtos", {}).get(state, [])
            if legacy
            else []
        )
        if selected and selected - {o["rtoCode"] for o in known}:
            raise ValueError(f"Unknown RTO in {state}")
        for office in offices if args.by_rto or selected else [None]:
            if office and selected and (office["rtoCode"] not in selected):
                continue
            scopes.append(
                {
                    "state": state,
                    "rto": str(office["rtoCode"]) if office else None,
                    "rto_name": office["rtoName"] if office else None,
                }
            )
    values = {key: sorted({o["value"] for o in catalog["options"][FILTERS[key]]}) for key in splits}
    if (
        not scopes
        and (
            not legacy
            or (
                not any(catalog.get("old_rtos", {}).values())
                and (not any(catalog.get("financial_rtos", {}).values()))
            )
        )
        or any((not v for v in values.values()))
    ):
        raise ValueError("Empty geography or filter selection")
    plan = dict(
        version=2,
        start=str(first),
        end=str(last),
        grain="year" if legacy else args.grain,
        scopes=scopes,
        axes=sorted(set(pairs)),
        available_axes=valid,
        filters=filters,
        split=values,
        archive_flags=sorted((o["value"] for o in catalog["options"]["archivedFlags"])),
    )
    if legacy:
        plan["legacy"] = True
        width = getattr(args, "legacy_batch_years", 1)
        if width != 1:
            if not 1 <= width <= 3:
                raise ValueError("Legacy registration batches support 1–3 years")
            plan["legacy_batch_years"] = width
        if getattr(args, "dashboard", None):
            plan["dashboard"] = args.dashboard
    if legacy and catalog.get("old_kinds"):
        extra = [
            dict(state=s, rto=str(o["rtoCode"]), rto_name=o["rtoName"])
            for s, offices in catalog["old_rtos"].items()
            for o in offices
            if not args.rtos or str(o["rtoCode"]) in args.rtos
        ]
        plan["old_scopes"] = {
            kind: [
                {
                    **s,
                    **(
                        {
                            "baseline_start_year": catalog["baseline_years"][kind][
                                s["state"] + ":" + s["rto"]
                            ]
                        }
                        if s["state"] + ":" + s["rto"]
                        in catalog.get("baseline_years", {}).get(kind, {})
                        else {}
                    ),
                }
                for s in extra
            ]
            for kind in catalog["old_kinds"]
        }
    if legacy:
        plan["old_ranges"] = first.year != last.year
    if legacy and "financials" in getattr(args, "dashboard", []) and ("financial_rtos" in catalog):
        plan["financial_scopes"] = [
            dict(state=state, rto=str(o["rtoCode"]), rto_name=o["rtoName"])
            for state, offices in catalog["financial_rtos"].items()
            for o in offices
            if not args.rtos or str(o["rtoCode"]) in args.rtos
        ]
        for scope in plan["financial_scopes"]:
            baseline = (
                catalog.get("baseline_years", {})
                .get("financials", {})
                .get(scope["state"] + ":" + scope["rto"])
            )
            if baseline is not None:
                scope["baseline_start_year"] = baseline
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    if plan["grain"] == "year" and last == today:
        plan["calendar_year_to_date"] = last.isoformat()
    per_scope = sum(
        (math.prod(map(len, partitions(plan, pair).values())) for pair in plan["axes"])
    ) + len(plan.get("dashboard", []))
    plan["query_count"] = (
        len(scopes) * sum((1 for _ in periods(str(first), str(last), plan["grain"]))) * per_scope
    )
    if plan.get("legacy_batch_years", 1) > 1 or "financial_scopes" in plan or "old_scopes" in plan:
        plan["query_count"] = sum((1 for _ in jobs(plan)))
    plan["plan_id"] = fingerprint(plan)
    return plan


def query_directory(root, query_id):
    return Path(root) / "queries" / query_id[:2] / query_id


def matching(job, args, first, last):
    if (
        args.states
        and job["state"] not in args.states
        or (args.rtos and job["rto"] not in args.rtos)
    ):
        return False
    legacy = getattr(args, "legacy", False)
    if bool(job.get("legacy")) != legacy:
        return False
    measures = getattr(args, "legacy_measures", None)
    if legacy and measures and ("all" not in measures):
        if job.get("measure", "registrations") not in measures:
            return False
    if not legacy and job["grain"] != args.grain:
        return False
    start, end = (date.fromisoformat(job["period_start"]), date.fromisoformat(job["period_end"]))
    if first is not None and (end < first or start > last):
        return False
    if not legacy and first is not None and (start < first or end > last):
        raise ValueError(
            "A stored period crosses the selection; fetch the requested dates at a finer grain"
        )
    return True


# Validated monthly permit, receipt and transaction aggregates.

DASHBOARD_VERSION = 3
DASHBOARD_DETAIL_WINDOW = 10000
DASHBOARD_PREFIX = "/analytics/publicdashboard/vahandashboard/"
DASHBOARD_MEASURES = {
    "permits": {
        "permit_type": "Permit Type",
        "permit_category": "Permit Category",
        "permit_purpose": "Permit Purpose",
        "permit_total": "Permit (Total)",
    },
    "receipts": {"revenue_total": "Revenue (Total)", "revenue_ytd": "Revenue (YTD)"},
    "transactions": {
        "transaction_total": "Transaction (Total)",
        "transaction_ytd": "Transaction (YTD)",
    },
}
DASHBOARD_DIMENSIONS = {
    key: value for mapping in DASHBOARD_MEASURES.values() for key, value in mapping.items()
}
DASHBOARD_UNCLASSIFIED = "Unclassified / not returned"


def dashboard_integer(value):
    if isinstance(value, str):
        value = value.replace(",", "").strip()
        if value.isdigit():
            value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError(f"Invalid nonnegative integer: {value!r}")
    return value


def dashboard_distribution(payload):
    if payload.get("success") is False:
        raise ValueError("Dashboard report was unsuccessful")
    labels, counts = (payload.get("labels"), payload.get("data"))
    if not isinstance(labels, list) or not isinstance(counts, list) or len(labels) != len(counts):
        raise ValueError("Distribution labels/counts do not align")
    if any((not isinstance(label, str) or not label.strip() for label in labels)) or len(
        set(labels)
    ) != len(labels):
        raise ValueError("Missing or duplicate distribution labels")
    return dict(zip(labels, map(dashboard_integer, counts)))


def dashboard_series(payload, year, total, prefix_length=None):
    """Accept a unique 12-month block that reconciles with the office counter."""
    values = payload.get(str(year))
    if values is None and total == 0:
        return ([0] * 12, "zero_annual_counter")
    if not isinstance(values, list):
        raise ValueError("Expected a monthly array for the requested year")
    if prefix_length is not None:
        if not 0 <= prefix_length <= 12 or not prefix_length <= len(values) <= prefix_length + 12:
            raise ValueError("Transaction blocks do not match the receipt series length")
        blocks = [values[prefix_length:]]
        selection = f"annual_counter_match_after_receipt_month_{prefix_length}"
    elif len(values) <= 12:
        blocks, selection = ([values], "annual_counter_match")
    elif len(values) == 24:
        blocks, selection = ([values[:12], values[12:]], "annual_counter_match_block")
    else:
        raise ValueError("Invalid monthly series length")
    blocks = [tuple(map(dashboard_integer, block)) + (0,) * (12 - len(block)) for block in blocks]
    matches = {block for block in blocks if sum(block) == total}
    if len(matches) != 1:
        raise ValueError("Monthly series does not uniquely reconcile with annual counter")
    selected = matches.pop()
    if len(blocks) > 1:
        selection += f"_{blocks.index(selected) + 1}"
    return (list(selected), selection)


def dashboard_office_name(label):
    label = re.sub("\\s*-\\s*[A-Z]{2}-?\\d+\\s*$", "", label, flags=re.I)
    return " ".join(label.casefold().split())


def dashboard_office_total(payload, expected=None, other_offices=()):
    """Accept scoped name aliases only when the current catalogue name is present."""
    values = dashboard_distribution(payload)
    labels = {dashboard_office_name(label) for label in values}
    if len(labels) > 1 and (
        not expected
        or dashboard_office_name(expected) not in labels
        or labels.intersection(other_offices)
    ):
        raise ValueError("Office counter returned multiple geographic scopes")
    return sum(values.values())


def dashboard_monthly_counts(payload, year, total):
    result, seen = ([0] * 12, set())
    for label, count in dashboard_distribution(payload).items():
        try:
            month = datetime.strptime(label, "%b-%Y").date()
        except ValueError:
            raise ValueError(f"Invalid permit month: {label!r}") from None
        if month.year != year or month.month in seen:
            raise ValueError("Permit month belongs to another year or is duplicated")
        seen.add(month.month)
        result[month.month - 1] = count
    if sum(result) != total:
        raise ValueError("Permit months do not reconcile with the annual classification count")
    return result


def dashboard_permit_details(request, job, total):
    """Recover exact month/classification counts from a complete dated export."""
    year = int(job["period_start"][:4])
    types = dashboard_distribution(request("permit/distribution", dimension="type"))
    if sum(types.values()) != total:
        raise ValueError("Permit types do not cover the detail export")
    result = {
        dimension: defaultdict(lambda: [0] * 12) for dimension in DASHBOARD_MEASURES["permits"]
    }
    unreturned = 0
    for label, expected in types.items():
        actual, months, page, page_size = (0, [0] * 12, 0, None)
        target = min(expected, DASHBOARD_DETAIL_WINDOW)
        while actual < target:
            payload = request("permit/details", dimension="type", value=label, page=page, size=1000)
            size = dashboard_integer(payload.get("size"))
            if (
                dashboard_integer(payload.get("totalRecords")) != expected
                or payload.get("page") != page
                or (not size)
                or (page_size is not None and size != page_size)
            ):
                raise ValueError("Permit detail pagination changed or does not reconcile")
            page_size, pages = (size, dashboard_integer(payload.get("totalPages")))
            target = min(expected, DASHBOARD_DETAIL_WINDOW // size * size)
            if pages != math.ceil(expected / size):
                raise ValueError("Permit detail page count is incomplete")
            records = payload.get("records")
            if not isinstance(records, list) or len(records) != min(size, expected - actual):
                raise ValueError("Incomplete permit detail page")
            for row in records:
                issued = date.fromisoformat(str(row.get("issueDate"))[:10])
                if (
                    issued.year != year
                    or row.get("stateCode") != job["state"]
                    or dashboard_integer(row.get("officeCode")) != int(job["rto"])
                ):
                    raise ValueError("Permit detail belongs to another scope")
                month = issued.month - 1
                months[month] += 1
                result["permit_total"]["All permits"][month] += 1
                result["permit_type"][label][month] += 1
                for dimension, field in [
                    ("permit_category", "pmtCategoryName"),
                    ("permit_purpose", "pmtPurposeName"),
                ]:
                    name = row.get(field)
                    name = (
                        name if isinstance(name, str) and name.strip() else DASHBOARD_UNCLASSIFIED
                    )
                    result[dimension][name][month] += 1
            actual += len(records)
            page += 1
        control = dashboard_monthly_counts(
            request("permit/monthwise", dimension="type", value=label), year, expected
        )
        residual = [a - b for a, b in zip(control, months)]
        if actual != target or min(residual) < 0 or sum(residual) != expected - actual:
            raise ValueError("Permit detail months do not reconcile with the type control")
        unreturned += expected - actual
        for month, missing in enumerate(residual):
            result["permit_total"]["All permits"][month] += missing
            result["permit_type"][label][month] += missing
            for dimension in ("permit_category", "permit_purpose"):
                if missing:
                    result[dimension][DASHBOARD_UNCLASSIFIED][month] += missing
    if sum(result["permit_total"]["All permits"]) != total:
        raise ValueError("Permit detail export does not reconcile with annual total")
    return (result, unreturned)


def dashboard_collect(client, job, directory):
    directory.mkdir(parents=True, exist_ok=True)
    metadata = dict(
        complete=False,
        source="dashboard",
        normalization_version=DASHBOARD_VERSION,
        fetched_at=datetime.now(timezone.utc).isoformat(),
        parameters=job["parameters"],
        source_url=BASE + DASHBOARD_PREFIX,
        metrics=list(DASHBOARD_MEASURES[job["measure"]].values()),
        quality_flags=[],
    )
    for name in ("cells.json", "cells.json.gz"):
        (directory / name).unlink(missing_ok=True)
    params = dict(
        stateCode=job["state"],
        rtoCode=job["rto"],
        fromYear=job["period_start"][:4],
        toYear=job["period_start"][:4],
    )
    year = int(params["fromYear"])
    if year < 1970:
        metadata["quality_flags"].append("source_dates_before_ui_range")
    responses, cells, cache = ([], [], {})

    def request(endpoint, **filters):
        query = {**params, **filters}
        key = (endpoint, json.dumps(query, sort_keys=True))
        if key in cache:
            return cache[key]
        response = (
            client.responses.get(client, DASHBOARD_PREFIX + endpoint, query)
            if vars(client).get("responses") is not None
            else client.request("GET", DASHBOARD_PREFIX + endpoint, params=query).json()
        )
        responses.append(dict(endpoint=endpoint, parameters=query, response=response))
        write_json(directory / "dashboard.json", responses)
        if not isinstance(response, dict) or response.get("success") is False:
            raise ValueError(f"Invalid dashboard response: {endpoint}")
        cache[key] = response
        return response

    def append(dimension, label, values):
        for month, count in enumerate(values, 1):
            if date(year, month, 1).isoformat() > job["period_end"]:
                if count:
                    raise ValueError("Nonzero future-month dashboard count")
                continue
            cells.append(
                dict(
                    dimension=dimension,
                    row_name=label,
                    column_name=f"{year}-{date(year, month, 1):%b}",
                    count=count,
                )
            )

    def chart(endpoint, total):
        anchor = min(year + year % 2, date.today().year)
        payload = request(endpoint, timePeriod=0, fromYear=str(anchor), toYear=str(anchor))
        if total and str(year) not in payload and (anchor != year):
            anchor = year
            payload = request(endpoint, timePeriod=0)
        metadata.setdefault("chart_years", {})[endpoint] = anchor
        return payload

    try:
        measure = job["measure"]
        if measure == "permits":
            total = dashboard_integer(request("permit/dashboardcount")["totalPermit"])
            metadata["classification_coverage"] = {}

            def classified(source, dimension):
                annual = (
                    dashboard_distribution(request("permit/distribution", dimension=source))
                    if total
                    else {}
                )
                if sum(annual.values()) > total:
                    raise ValueError("Permit classifications exceed the control total")
                if len({label.strip().casefold() for label in annual}) != len(annual):
                    raise ValueError("Permit aggregate labels are case ambiguous")
                labelled = [0] * 12
                for label, count in annual.items():
                    if label == DASHBOARD_UNCLASSIFIED:
                        raise ValueError("Source label collides with derived residual label")
                    values = dashboard_monthly_counts(
                        request("permit/monthwise", dimension=source, value=label), year, count
                    )
                    labelled = [a + b for a, b in zip(labelled, values)]
                    append(dimension, label, values)
                return labelled

            try:
                control = classified("type", "permit_type")
                if sum(control) != total:
                    raise ValueError("Labelled permit types do not cover the annual control")
                append("permit_total", "All permits", control)
                metadata["classification_coverage"]["permit_type"] = dict(
                    total=total, labelled=total, unclassified=0
                )
                for source, dimension in [
                    ("name", "permit_category"),
                    ("purpose", "permit_purpose"),
                ]:
                    labelled = classified(source, dimension)
                    residual = [a - b for a, b in zip(control, labelled)]
                    if min(residual) < 0:
                        raise ValueError("Permit monthly classifications exceed control totals")
                    missing = sum(residual)
                    metadata["classification_coverage"][dimension] = dict(
                        total=total, labelled=sum(labelled), unclassified=missing
                    )
                    if missing:
                        append(dimension, DASHBOARD_UNCLASSIFIED, residual)
                        metadata["quality_flags"].append(f"derived_unclassified_{dimension}")
            except ValueError as error:
                cells.clear()
                recovered, unreturned = dashboard_permit_details(request, job, total)
                metadata["aggregate_error"] = str(error)
                metadata["quality_flags"] = [
                    (
                        "capped_permit_detail_fallback"
                        if unreturned
                        else "complete_permit_detail_fallback"
                    )
                ]
                metadata.update(detail_unreturned=unreturned, detail_complete=not unreturned)
                metadata["classification_coverage"] = {}
                for dimension, labels in recovered.items():
                    for label, values in labels.items():
                        append(dimension, label, values)
                    if dimension != "permit_total":
                        missing = sum(labels.get(DASHBOARD_UNCLASSIFIED, []))
                        metadata["classification_coverage"][dimension] = dict(
                            total=total, labelled=total - missing, unclassified=missing
                        )
                metadata["detail_fallback"] = True
            metadata["control_total"] = total
            selection = (
                "labelled_permit_details"
                if metadata.get("detail_fallback")
                else "labelled_permit_months"
            )
        else:
            receipts = measure == "receipts"
            counter = "top5chartRevenueFee" if receipts else "top5TransactionStateRto"
            endpoint = "revenueFeeLineChart" if receipts else "transactionLineChart"
            counter_payload = request(counter, timePeriod=0)
            others = set()
            if (
                len({dashboard_office_name(label) for label in counter_payload.get("labels", [])})
                > 1
            ):
                for path in directory.parents[2].glob("catalog-*.json"):
                    offices = read_json(path).get("rtos", {}).get(job["state"], [])
                    others.update(
                        (
                            dashboard_office_name(o["rtoName"])
                            for o in offices
                            if int(o["rtoCode"]) != int(job["rto"])
                        )
                    )
            total = dashboard_office_total(counter_payload, job.get("rto_name"), others)
            if len(counter_payload.get("labels", [])) > 1:
                metadata["quality_flags"].append("office_name_aliases")
            metadata["counter_entries"] = dashboard_distribution(counter_payload)
            payload = chart(endpoint, total)
            metadata["source_series_length"] = len(payload.get(str(year), []))
            if receipts and metadata["source_series_length"] > 12:
                raise ValueError("Receipt series contains more than twelve months")
            prefix = None
            if not receipts:
                receipt_values = chart("revenueFeeLineChart", total).get(str(year), [])
                if not isinstance(receipt_values, list) or len(receipt_values) > 12:
                    raise ValueError("Invalid receipt series for transaction block boundary")
                prefix = len(receipt_values)
                metadata["receipt_series_length"] = prefix
            try:
                values, selection = dashboard_series(payload, year, total, prefix_length=prefix)
            except ValueError as error:
                if (
                    str(error) != "Monthly series does not uniquely reconcile with annual counter"
                    and str(year) in payload
                ):
                    raise
                values, selection = (None, "unreconciled_monthly_series_ytd_only")
                metadata["quality_flags"].append("monthly_counter_mismatch")
            dimension = "revenue_total" if receipts else "transaction_total"
            label = "Tax and fee receipts" if receipts else "All transactions"
            raw = payload.get(str(year), [])
            block = raw if receipts else raw[prefix:]
            monthly_known = values is not None and (total == 0 or len(block) == 12)
            metadata["monthly_coverage"] = (
                "complete"
                if monthly_known
                else (
                    "unavailable_counter_mismatch"
                    if values is None
                    else "unavailable_unlabelled_short_series"
                )
            )
            if monthly_known:
                append(dimension, label, values)
            else:
                metadata["unanchored_monthly_values"] = block
                metadata["quality_flags"].append("monthly_dates_unavailable")
                metadata["metrics"].remove(DASHBOARD_DIMENSIONS[dimension])
            month = date.fromisoformat(job["period_end"]).month
            cells.append(
                dict(
                    dimension="revenue_ytd" if receipts else "transaction_ytd",
                    row_name=label,
                    column_name=f"{year}-{date(year, month, 1):%b}",
                    count=total,
                )
            )
            if total == 0 and any((dashboard_integer(v) for v in block)):
                cells.clear()
                metadata["metrics"] = []
                metadata["quality_flags"].append("inconsistent_zero_counter")
            metadata.update(control_total=total, unit="INR" if receipts else "transactions")
            if not receipts:
                metadata["quality_flags"].append("monthly_block_inferred_from_annual_counter")
        metadata["series_selection"] = selection
        content = json.dumps(cells) + "\n"
        (directory / "cells.json").write_text(content)
        metadata.update(
            complete=True,
            cell_count=len(cells),
            count_sum=sum((c["count"] for c in cells)),
            cells_sha256=hashlib.sha256(content.encode()).hexdigest(),
        )
        return metadata
    except Exception as error:
        metadata["error"] = str(error)
        raise
    finally:
        metadata["stats"] = dict(client.stats)
        write_json(directory / "query.json", metadata)


# Read public VAHAN4 fee, tax and transaction-purpose drilldowns.

OLD_DASHBOARD_URL = "https://vahan.parivahan.gov.in/vahan4dashboard/"
OLD_DASHBOARD_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
OLD_DASHBOARD_TABLES = {
    "panel_rev_fee": ("datatable_purpose_fee", "revenue_fee"),
    "panel_rev_tax": ("datatable_purpose_tax", "revenue_tax"),
    "panel_trans": ("datatable_purpose", "transaction_purpose"),
}
OLD_DASHBOARD_DIMENSIONS = {
    "revenue_fee": "Revenue (Fee)",
    "revenue_tax": "Revenue (Tax)",
    "transaction_purpose": "Transaction",
}
OLD_DASHBOARD_REGISTRATION_DIMENSIONS = {
    "vehicle_category": "Registration Category",
    "vehicle_class": "Registration Class",
    "fuel": "Registration Fuel",
    "manufacturer": "Registration Manufacturer",
    "emission_standard": "Registration Standard",
}
OLD_DASHBOARD_PERMIT_DIMENSIONS = {
    "permit_type": "Permit Type",
    "permit_category": "Permit Category",
    "permit_purpose": "Permit Purpose",
}
OLD_DASHBOARD_ALL_DIMENSIONS = {
    **OLD_DASHBOARD_DIMENSIONS,
    **OLD_DASHBOARD_REGISTRATION_DIMENSIONS,
    **OLD_DASHBOARD_PERMIT_DIMENSIONS,
}
OLD_DASHBOARD_TABLES.update(
    {
        "panel_vhCatg": ("datatable_Catg", "vehicle_category"),
        "panel_vhClass": ("datatable_VhClass", "vehicle_class"),
        "panel_fuel": ("datatable_fuel", "fuel"),
        "panel_maker": ("datatable_maker", "manufacturer"),
        "panel_norms": ("datatable_norms", "emission_standard"),
        "panel_permitType": ("datatable_permitType", "permit_type"),
        "panel_permitCatg": ("datatable_permitCatg", "permit_category"),
        "panel_permitPurpose": ("datatable_permitPurpose", "permit_purpose"),
    }
)
OLD_DASHBOARD_GROUPS = {
    "financials": [("revenue", ["panel_rev_fee", "panel_rev_tax"]), ("trans", ["panel_trans"])],
    "old_registrations": [
        ("regn", ["panel_vhCatg", "panel_vhClass", "panel_fuel", "panel_maker", "panel_norms"])
    ],
    "old_permits": [("permit", ["panel_permitType", "panel_permitCatg", "panel_permitPurpose"])],
}
OLD_DASHBOARD_KINDS = {
    "financials": OLD_DASHBOARD_DIMENSIONS,
    "old_registrations": OLD_DASHBOARD_REGISTRATION_DIMENSIONS,
    "old_permits": OLD_DASHBOARD_PERMIT_DIMENSIONS,
}


def old_dashboard_width(target):
    return 4 if target in ("panel_rev_fee", "panel_rev_tax") else 1


def old_dashboard_marginal_table(html, target):
    soup = BeautifulSoup(html, "html.parser")
    root = soup.find(id=target)
    if root is None or root.select(".ui-paginator-next:not(.ui-state-disabled)"):
        raise ValueError(f"Missing or paginated marginal table: {target}")
    rows, seen, groups, counts = ({}, set(), {}, defaultdict(int))
    group = None
    source_rows = 0
    for tr in root.select("tbody tr"):
        cells = tr.find_all("td", recursive=False)
        if len(cells) == 1 and "ui-widget-header" in tr.get("class", []):
            match = re.fullmatch("(.*?)\\s+([\\d,]+)", cells[0].get_text(" ", strip=True))
            if not match or match[1] in groups:
                raise ValueError("Invalid marginal group header")
            group = match[1]
            groups[group] = dashboard_integer(match[2])
            continue
        if len(cells) != 2:
            if "no records found" in tr.get_text(" ", strip=True).lower():
                continue
            raise ValueError("Unrecognized marginal table row")
        label = cells[0].select_one("a,span.ui-commandlink,label")
        name = (label or cells[0]).get_text(" ", strip=True)
        count = dashboard_integer(cells[1].get_text(strip=True))
        source_rows += 1
        if name.casefold() in ("total", "grand total"):
            if count not in (counts[group], sum((v[0] for v in rows.values()))):
                raise ValueError("Marginal footer does not reconcile")
            continue
        if not name or (group, name) in seen:
            raise ValueError("Missing or duplicate marginal label")
        seen.add((group, name))
        rows[name] = [rows.get(name, [0])[0] + count]
        counts[group] += count
    if any((counts[g] != total for g, total in groups.items())):
        raise ValueError("Marginal groups do not reconcile")
    script = soup.find(id=target + "_s")
    limit = re.search("scrollLimit:(\\d+)", script.get_text() if script else "")
    if limit and int(limit[1]) and (int(limit[1]) not in (source_rows, len(groups))):
        raise ValueError("Marginal export has unreturned rows")
    return rows


def old_dashboard_remote(html, target):
    for script in BeautifulSoup(html, "html.parser").select("script"):
        source = script.get_text()
        if f'u:"{target}"' in source:
            match = re.search('s:"([^"]+)"', source)
            if match:
                return match[1]
    raise ValueError(f"Missing advertised remote command: {target}")


def old_dashboard_table(html, target):
    if target not in ("datatable_purpose_fee", "datatable_purpose_tax", "datatable_purpose"):
        return old_dashboard_marginal_table(html, target)
    root = BeautifulSoup(html, "html.parser").find(id=target)
    if root is None:
        raise ValueError(f"Missing source table: {target}")
    if root.select(".ui-paginator-next:not(.ui-state-disabled)"):
        raise ValueError("Unexpected paginated financial table")
    rows = {}
    for tr in root.select("tbody tr"):
        label = tr.select_one("a, span.ui-commandlink")
        if label is None:
            if "No records found" not in tr.get_text(" ", strip=True):
                raise ValueError("Unrecognized financial table row")
            continue
        name = label.get_text(" ", strip=True)
        amounts = [
            c.get_text(strip=True)
            for c in tr.select("td")[1:]
            if re.fullmatch("-?[\\d,]+", c.get_text(strip=True))
        ]
        values = [
            (-1 if value.startswith("-") else 1) * dashboard_integer(value.lstrip("-"))
            for value in amounts
        ]
        expected = 1 if target == "datatable_purpose" else 4
        if not name or name in rows or len(values) != expected:
            raise ValueError("Missing, duplicate or incomplete financial purpose")
        dashboard_integer(values[-1])
        if expected == 4 and sum(values[:3]) != values[-1]:
            raise ValueError("Payment modes do not reconcile")
        rows[name] = values
    return rows


class old_dashboard_UnavailableOffice(ValueError):
    pass


class old_dashboard_UnavailablePeriod(ValueError):
    pass


class old_dashboard_Dashboard:

    def __init__(self, client):
        self.client = client
        self.html = client.request("GET", OLD_DASHBOARD_URL).text
        soup = BeautifulSoup(self.html, "html.parser")
        form = soup.find("form")
        if form is None:
            raise ValueError("Missing public dashboard form")
        self.url = urljoin(OLD_DASHBOARD_URL, form["action"])
        self.fields = {}
        for field in form.select("input[name], select[name]"):
            if field.name == "input":
                if field.get("type") not in ("checkbox", "radio") or field.has_attr("checked"):
                    self.fields[field["name"]] = field.get("value", "")
            else:
                options = field.select("option")
                choice = next(
                    (o for o in options if o.has_attr("selected")), options[0] if options else None
                )
                self.fields[field["name"]] = choice.get("value", "") if choice else ""
        self.state_field = next(
            (
                s["name"]
                for s in soup.select("select")
                if any((o.get("value") == "KA" for o in s.select("option")))
            )
        )
        self.state_names = {
            o.get("value"): o.get_text(" ", strip=True)
            for o in soup.find("select", attrs={"name": self.state_field}).select("option")
        }
        self.states = set(self.state_names)
        self.scope = None
        self.annual_panels = {}
        self.initialized = {"revenue", "trans"}
        for panel in ("initialBlock", "mainpagepnl_revenue", "mainpagepnl_trans"):
            self.panel(self.html, panel)

    def ajax(self, source, render="", extra=None, event=False):
        fields = {
            **self.fields,
            "javax.faces.partial.ajax": "true",
            "javax.faces.source": source,
            "javax.faces.partial.execute": source if event else "@all",
        }
        if render:
            fields["javax.faces.partial.render"] = render
        if event:
            fields.update(
                {"javax.faces.behavior.event": "change", "javax.faces.partial.event": "change"}
            )
        else:
            fields[source] = source
        fields.update(extra or {})
        response = self.client.request(
            "POST",
            self.url,
            data=fields,
            headers={"Faces-Request": "partial/ajax", "Referer": OLD_DASHBOARD_URL},
        )
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError as error:
            raise ValueError("Invalid public dashboard response") from error
        if (
            root.tag != "partial-response"
            or root.find(".//error") is not None
            or root.find(".//redirect") is not None
        ):
            error = root.find(".//error-name")
            reason = error.text if error is not None else "unexpected response or redirect"
            raise ValueError(f"Public dashboard session failed: {reason} ({source})")
        fragments = []
        for node in root.iter("update"):
            if "ViewState" in node.get("id", ""):
                self.fields["javax.faces.ViewState"] = node.text
            else:
                fragments.append(node.text or "")
        return "\n".join(fragments)

    def panel(self, html, target):
        return self.ajax(old_dashboard_remote(html, target), target)

    def click(self, link):
        script = link.get("onclick", "")
        extra = dict(re.findall('name:"([^"]+)",value:"([^"]+)"', script))
        return self.ajax(link["id"], "infoMsg" if 'u:"infoMsg"' in script else "", extra)

    def offices(self, state):
        if state not in self.states:
            return []
        body = self.ajax(
            self.state_field.removesuffix("_input"), "selectedRto", {self.state_field: state}, True
        )
        self.fields[self.state_field] = state
        rows = []
        for option in BeautifulSoup(body, "html.parser").select("option[value]"):
            code = option["value"]
            if code.isdigit() and int(code) > 0:
                name = re.sub(
                    "\\s*-\\s*(?:[A-Z]{2}|null)" + re.escape(code) + "\\s*\\([^)]*\\)\\s*$",
                    "",
                    option.get_text(" ", strip=True),
                    flags=re.I,
                )
                rows.append(dict(rtoCode=int(code), rtoName=name))
        self.scope = None
        self.annual_panels.clear()
        return rows

    def select(self, state, rto):
        if state not in self.states:
            raise old_dashboard_UnavailableOffice(f"State not advertised by VAHAN4: {state}")
        if self.scope != (state, rto):
            body = self.ajax(
                self.state_field.removesuffix("_input"),
                "selectedRto",
                {self.state_field: state},
                True,
            )
            self.fields[self.state_field] = state
            options = BeautifulSoup(body, "html.parser").select("option")
            if str(rto) not in {o.get("value") for o in options}:
                raise old_dashboard_UnavailableOffice(
                    f"Office not advertised by VAHAN4: {state}/{rto}"
                )
            self.ajax("selectedRto", extra={"selectedRto_input": str(rto)}, event=True)
            self.fields["selectedRto_input"] = str(rto)
            self.scope = (state, rto)
            self.annual_panels.clear()

    def year_detail(self, category, year):
        if category not in self.initialized:
            self.panel(self.html, "mainpagepnl_" + category)
            self.initialized.add(category)
        if category not in self.annual_panels:
            self.annual_panels[category] = self.panel(self.html, "pnl_" + category)
        links = BeautifulSoup(self.annual_panels[category], "html.parser").select("a[onclick]")
        years = sorted(
            {
                int(a.get_text(strip=True).rstrip(":"))
                for a in links
                if a.get_text(strip=True).rstrip(":").isdigit()
            }
        )
        label = "Till Today" if year == 0 else str(year)
        link = next((a for a in links if a.get_text(strip=True).rstrip(":") == label), None)
        if link is not None:
            return (self.click(link), years)
        if not years:
            raise old_dashboard_UnavailablePeriod("No public year selector")
        seed = next((a for a in links if a.get_text(strip=True).rstrip(":") == str(max(years))))
        detail = self.click(seed)
        header = self.panel(detail, "panelHeader")
        annual = next(
            (
                a
                for a in BeautifulSoup(header, "html.parser").select("a[onclick]")
                if a.get_text(strip=True) == str(max(years))
            )
        )
        return (self.ajax(annual["id"], "infoMsg", dict(year=str(year), month=str(year))), years)

    def header(self, detail, job, year):
        if year == 0:
            panel = BeautifulSoup(detail, "html.parser").find(id="panelHeader")
            if panel is None:
                raise ValueError("Missing all-time report scope")
            header = str(panel)
        else:
            header = self.panel(detail, "panelHeader")
        title = " ".join(
            BeautifulSoup(header, "html.parser").get_text(" ", strip=True).casefold().split()
        )
        code = (
            "\\b(?:" + re.escape(job["state"]) + "|null)" + re.escape(str(job["rto"])) + "\\b"
            if job.get("rto")
            else "\\bfor all state\\b"
        )
        label = "till today" if year == 0 else str(year)
        if f"({label})" not in title or not re.search(code, title, re.I):
            raise ValueError("Old dashboard returned another office or year")
        return header

    def annual(self, job, year):
        totals, unavailable = ({}, [])
        for category, targets in OLD_DASHBOARD_GROUPS[job["parameters"]["yAxis"]]:
            detail, _ = self.year_detail(category, year)
            self.header(detail, job, year)
            for target in targets:
                try:
                    rows = old_dashboard_table(
                        self.panel(detail, target), OLD_DASHBOARD_TABLES[target][0]
                    )
                except ValueError as error:
                    if (
                        year == 0
                        and job["parameters"]["yAxis"] == "old_registrations"
                        and ("EvaluationException" in str(error))
                    ):
                        unavailable.append(OLD_DASHBOARD_TABLES[target][1])
                        continue
                    raise
                totals[OLD_DASHBOARD_TABLES[target][1]] = [
                    sum((v[i] for v in rows.values())) for i in range(old_dashboard_width(target))
                ]
        if unavailable and (len(totals) < 2 or len({tuple(v) for v in totals.values()}) != 1):
            raise ValueError("Available all-time registration controls do not reconcile")
        if year == 0:
            self.unavailable_controls = unavailable
        return totals

    def old_dashboard_collect(self, job, directory):
        directory.mkdir(parents=True, exist_ok=True)
        write_json(directory / "query.json", dict(complete=False, parameters=job["parameters"]))
        for filename in ("cells.json", "cells.json.gz"):
            (directory / filename).unlink(missing_ok=True)
        self.select(job["state"], job["rto"])
        year = int(job["period_start"][:4])
        last_month = date.fromisoformat(job["period_end"]).month
        cells, controls, responses, available, discrepancies, zero_months = ([], {}, {}, [], {}, {})
        annual_totals = {}
        for category, targets in OLD_DASHBOARD_GROUPS[job["parameters"]["yAxis"]]:
            detail, years = self.year_detail(category, year)
            available.append(years)
            annual_tables = {
                t: old_dashboard_table(self.panel(detail, t), OLD_DASHBOARD_TABLES[t][0])
                for t in targets
            }
            active = [t for t in targets if any((v[-1] for v in annual_tables[t].values()))]
            header = self.header(detail, job, year)
            monthly = {}
            for link in BeautifulSoup(header if active else "", "html.parser").select("a[onclick]"):
                label = link.get_text(strip=True)
                if (
                    label not in OLD_DASHBOARD_MONTHS
                    or OLD_DASHBOARD_MONTHS.index(label) >= last_month
                ):
                    continue
                month = OLD_DASHBOARD_MONTHS.index(label) + 1
                md = self.click(link)
                monthly[month] = {
                    t: old_dashboard_table(self.panel(md, t), OLD_DASHBOARD_TABLES[t][0])
                    for t in active
                }
            missing = sorted(set(range(1, last_month + 1)) - set(monthly))
            for target in targets:
                annual_rows = annual_tables[target]
                totals = defaultdict(lambda: [0] * old_dashboard_width(target))
                for month, tables in monthly.items():
                    for name, values in tables.get(target, {}).items():
                        totals[name] = [a + b for a, b in zip(totals[name], values)]
                        cells.append(
                            dict(
                                dimension=OLD_DASHBOARD_TABLES[target][1],
                                row_name=name,
                                column_name=f"{year}-{date(year, month, 1):%b}",
                                count=values[-1],
                            )
                        )
                names = totals.keys() | annual_rows.keys()
                size = old_dashboard_width(target)
                differences = {
                    n: dict(
                        annual=annual_rows.get(n, [0] * size), monthly=totals.get(n, [0] * size)
                    )
                    for n in names
                    if totals.get(n, [0] * size) != annual_rows.get(n, [0] * size)
                }
                if differences and missing:
                    raise ValueError("Unreturned financial months cannot be reconciled")
                if differences and year != date.today().year:
                    raise ValueError(f"Annual/monthly financial purposes disagree: {target}")
                if differences:
                    discrepancies[target] = differences
                controls[OLD_DASHBOARD_ALL_DIMENSIONS[OLD_DASHBOARD_TABLES[target][1]]] = sum(
                    (v[-1] for v in annual_rows.values())
                )
                annual_totals[OLD_DASHBOARD_TABLES[target][1]] = [
                    sum((v[i] for v in annual_rows.values())) for i in range(size)
                ]
            zero_months[category] = missing
            responses[category] = dict(annual=annual_tables, months=monthly)
        write_json(directory / "financials.json", responses)
        content = json.dumps(cells) + "\n"
        (directory / "cells.json").write_text(content)
        metadata = dict(
            source="old_dashboard",
            source_url=OLD_DASHBOARD_URL,
            normalization_version=2,
            complete=True,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            parameters=job["parameters"],
            state=job["state"],
            rto=job["rto"],
            period_start=job["period_start"],
            period_end=job["period_end"],
            provisional=year == date.today().year,
            metrics=sorted(controls),
            control_totals=controls,
            annual_totals=annual_totals,
            available_years=available,
            quality_flags=(
                (["provisional_annual_monthly_difference"] if discrepancies else [])
                if controls
                else ["year_not_advertised"]
            ),
            annual_monthly_differences=discrepancies,
            verified_zero_months=zero_months,
            monthly_coverage="complete" if controls else "unavailable",
            cell_count=len(cells),
            count_sum=sum((c["count"] for c in cells)),
            cells_sha256=hashlib.sha256(content.encode()).hexdigest(),
        )
        write_json(directory / "query.json", metadata)
        return metadata


def old_dashboard_collect(client, job, directory):
    directory.mkdir(parents=True, exist_ok=True)
    write_json(directory / "query.json", dict(complete=False, parameters=job["parameters"]))
    for filename in ("cells.json", "cells.json.gz"):
        (directory / filename).unlink(missing_ok=True)
    if vars(client).get("old_dashboard") is None:
        client.old_dashboard = old_dashboard_Dashboard(client)
    try:
        if job.get("range"):
            return old_history_collect(client.old_dashboard, job, directory)
        return client.old_dashboard.collect(job, directory)
    except (old_dashboard_UnavailableOffice, old_dashboard_UnavailablePeriod) as error:
        content = b"[]\n"
        (directory / "cells.json").write_bytes(content)
        metadata = dict(
            source="old_dashboard",
            source_url=OLD_DASHBOARD_URL,
            normalization_version=2,
            complete=True,
            parameters=job["parameters"],
            fetched_at=datetime.now(timezone.utc).isoformat(),
            metrics=[],
            quality_flags=[
                (
                    "office_not_advertised"
                    if isinstance(error, old_dashboard_UnavailableOffice)
                    else "year_controls_not_available"
                )
            ],
            availability_detail=str(error),
            cell_count=0,
            count_sum=0,
            cells_sha256=hashlib.sha256(content).hexdigest(),
        )
        write_json(directory / "query.json", metadata)
        return metadata
    except Exception:
        del client.old_dashboard
        raise


def old_dashboard_discover(client, states):
    if vars(client).get("old_dashboard") is None:
        client.old_dashboard = old_dashboard_Dashboard(client)
    dashboard = client.old_dashboard
    return {state: dashboard.offices(state) for state in states}


# Monthly VAHAN metrics in the historical eight-column schema.

LEGACY_MEASURES = {**DASHBOARD_MEASURES, "financials": OLD_DASHBOARD_DIMENSIONS}
LEGACY_METRICS = {
    "vehicleCategoryDescription": "Registration Category",
    "vehicleClass": "Registration Class",
    "vehicleFuel": "Registration Fuel",
    "vehicleMakerName": "Registration Manufacturer",
    "vehiclePollutionNorm": "Registration Standard",
}
LEGACY_AXIS_PAIRS = [f"{axis}:month" for axis in LEGACY_METRICS]
LEGACY_DIMENSION_METRICS = {
    "vehicle_category": "Registration Category",
    "vehicle_class": "Registration Class",
    "fuel": "Registration Fuel",
    "manufacturer": "Registration Manufacturer",
    "emission_standard": "Registration Standard",
}
LEGACY_DIMENSION_METRICS.update(DASHBOARD_DIMENSIONS)
LEGACY_DIMENSION_METRICS.update(OLD_DASHBOARD_ALL_DIMENSIONS)
LEGACY_SCHEMA = {
    "State": pl.String,
    "RTO": pl.Int64,
    "RTO Name": pl.String,
    "Year": pl.Int64,
    "Month": pl.Int64,
    "Metric": pl.String,
    "Name": pl.String,
    "Count": pl.Int64,
}
LEGACY_SORT_COLUMNS = ["State", "RTO", "Year", "Month", "Metric", "Name"]


def legacy_configure(args, fetching=False):
    """Resolve mode defaults and reject options the legacy table cannot represent."""
    legacy = getattr(args, "legacy", False)
    args.grain = args.grain or ("month" if legacy else "day")
    args.raw_dir = args.raw_dir or Path("raw/portal-legacy" if legacy else "raw/portal")
    if not legacy:
        if getattr(args, "legacy_measures", None):
            raise ValueError("--legacy-measures requires --legacy")
        return
    if args.grain != "month":
        raise ValueError("--legacy requires monthly grain")
    if fetching:
        if args.axes is not None or args.split or args.filters:
            raise ValueError(
                "--legacy uses fixed monthly metrics; --axes, --split and --filters are unsupported"
            )
        measures = getattr(args, "legacy_measures", None) or ["all"]
        if "all" in measures and len(measures) != 1:
            raise ValueError("Use all alone in --legacy-measures")
        selected = {"registrations", *LEGACY_MEASURES} if measures == ["all"] else set(measures)
        args.axes = LEGACY_AXIS_PAIRS if "registrations" in selected else []
        args.dashboard = sorted(selected & LEGACY_MEASURES.keys())
        args.by_rto = True
        if not any(
            (
                getattr(args, key) is not None
                for key in ("date", "start", "end", "year", "month", "day")
            )
        ):
            today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
            previous = today.replace(day=1) - timedelta(days=1)
            args.year, args.month = (previous.year, previous.month)


def legacy_validate_range(first, last, frozen=()):
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    if first is not None and (
        first.day != 1
        or (
            last.day != calendar.monthrange(last.year, last.month)[1]
            and last != today
            and (last not in frozen)
        )
    ):
        raise ValueError(
            "--legacy requires whole calendar months (the current month may end today)"
        )


def legacy_validate_cells(job, cells):
    """Check source axes and each distinct month before publication."""
    params = job["parameters"]
    dashboard = job.get("source") in {"dashboard", "old_dashboard"}
    allowed = (
        OLD_DASHBOARD_KINDS.get(params["yAxis"], LEGACY_MEASURES.get(job.get("measure"), {}))
        if dashboard
        else LEGACY_METRICS
    )
    if (
        not allowed
        or params["xAxis"] != "monthWise"
        or (not job["rto"])
        or (not dashboard and params["yAxis"] not in LEGACY_METRICS)
    ):
        raise ValueError("Invalid legacy query scope or axes")
    if dashboard and any((c.get("dimension") not in allowed for c in cells)):
        raise ValueError("Unexpected dashboard cell dimension")
    months = {}
    for label in {cell["column_name"] for cell in cells}:
        try:
            month = datetime.strptime(label, "%Y-%b").strftime("%Y-%m")
        except (TypeError, ValueError):
            raise ValueError(f"Invalid legacy month label: {label!r}") from None
        if not job["period_start"][:4] <= month[:4] <= job["period_end"][:4]:
            raise ValueError("Legacy month lies outside source period")
        months[label] = month
    for cell in cells:
        month = months[cell["column_name"]]
        if not job["period_start"][:7] <= month <= job["period_end"][:7] and cell["count"] != 0:
            raise ValueError("Legacy month lies outside source period")


def legacy_public_table(frame, first, last):
    """Project monthly source cells without summing overlapping cross-tabs."""
    frame = frame.with_columns(pl.col("column_value").str.strptime(pl.Date, "%Y-%b").alias("month"))
    frame = frame.filter(pl.col("month").is_between(pl.col("period_start"), pl.col("period_end")))
    if first is not None:
        frame = frame.filter(pl.col("month").is_between(first, last))
    return frame.select(
        pl.col("state_code").alias("State"),
        pl.col("rto_code").alias("RTO"),
        pl.col("rto_name").alias("RTO Name"),
        pl.col("month").dt.year().cast(pl.Int64).alias("Year"),
        pl.col("month").dt.month().cast(pl.Int64).alias("Month"),
        pl.col("row_dimension").replace_strict(LEGACY_DIMENSION_METRICS).alias("Metric"),
        pl.col("row_value").alias("Name"),
        pl.col("registrations").alias("Count"),
    ).sort(LEGACY_SORT_COLUMNS)


def legacy_source_catalog(client, catalog, args):
    if not getattr(args, "legacy", False):
        return catalog
    dashboard = getattr(args, "dashboard", [])
    catalog = {
        k: v
        for k, v in catalog.items()
        if k not in ("old_kinds", "old_rtos", "financial_rtos", "baseline_years")
    }
    kinds = (
        []
        if getattr(args, "primary_only", False)
        else (["old_registrations"] if args.axes else [])
        + (["old_permits"] if "permits" in dashboard else [])
    )
    if not kinds and "financials" not in dashboard:
        return catalog
    advertised = catalog.get("old_advertised_rtos")
    if advertised is None:
        advertised = old_dashboard_discover(client, catalog["rtos"])
    catalog = {**catalog, "old_advertised_rtos": advertised, "old_kinds": kinds}
    catalog["old_rtos"] = {
        s: [o for o in rows if o["rtoCode"] not in {r["rtoCode"] for r in catalog["rtos"][s]}]
        for s, rows in advertised.items()
    }
    if "financials" in dashboard:
        catalog["financial_rtos"] = {
            s: rows
            + [o for o in catalog["rtos"][s] if o["rtoCode"] not in {r["rtoCode"] for r in rows}]
            for s, rows in advertised.items()
        }
    path = getattr(args, "output", None) or Path("data/vehicle-statistics.parquet")
    selected = kinds + (["financials"] if "financials" in dashboard else [])
    catalog["baseline_years"] = {
        kind: legacy_baseline_years(
            path, list(OLD_DASHBOARD_KINDS[kind].values()), list(catalog["rtos"])
        )
        for kind in selected
        if kind == "financials" or any(catalog["old_rtos"].values())
    }
    return catalog


def legacy_baseline_years(path, metrics, states):
    if not path.exists():
        return {}
    frame = (
        pl.scan_parquet(path)
        .filter(
            pl.col("State").is_in(states) & pl.col("Metric").is_in(metrics) & (pl.col("Count") > 0)
        )
        .group_by("State", "RTO")
        .agg(pl.col("Year").min())
        .collect()
    )
    return {f"{r['State']}:{r['RTO']}": r["Year"] for r in frame.iter_rows(named=True)}


def legacy_snapshot_ends(raw_dir):
    for path in (raw_dir / "plans").glob("*.json"):
        plan = read_json(path)
        expected = plan.pop("plan_id", None)
        if (
            plan.get("legacy")
            and plan.get("calendar_year_to_date")
            and (fingerprint(plan) == expected)
        ):
            yield date.fromisoformat(plan["calendar_year_to_date"])


# Compress checksum-verified normalized snapshots without changing their contents.


def cache_compress(directory):
    source = directory / "cells.json"
    if not source.exists() or not valid_raw(directory):
        return 0
    metadata = (directory / "query.json").read_bytes()
    content = source.read_bytes()
    expected = read_json(directory / "query.json")["cells_sha256"]
    if hashlib.sha256(content).hexdigest() != expected:
        return 0
    packed = gzip.compress(content, compresslevel=1, mtime=0)
    if len(packed) >= len(content):
        return 0
    target = source.with_suffix(".json.gz")
    temporary = target.with_suffix(".gz.tmp")
    temporary.write_bytes(packed)
    if (
        hashlib.sha256(gzip.decompress(temporary.read_bytes())).hexdigest() != expected
        or (directory / "query.json").read_bytes() != metadata
        or source.read_bytes() != content
    ):
        temporary.unlink()
        raise ValueError(f"Snapshot changed during compression: {directory}")
    temporary.replace(target)
    source.unlink()
    return len(content) - len(packed)


def cache_pack(source):
    """Losslessly compress an archived source file, retaining changed originals."""
    target = source.with_suffix(source.suffix + ".gz")
    if target.exists():
        return 0
    content = source.read_bytes()
    packed = gzip.compress(content, compresslevel=1, mtime=0)
    if len(packed) >= len(content):
        return 0
    temporary = target.with_suffix(".gz.tmp")
    temporary.write_bytes(packed)
    if gzip.decompress(temporary.read_bytes()) != content or source.read_bytes() != content:
        temporary.unlink()
        raise ValueError(f"Source changed during compression: {source}")
    temporary.replace(target)
    source.unlink()
    return len(content) - len(packed)


def cache_archive_queries(raw_dir):
    """Compact completed query files without changing their contents or identities."""
    import zipfile

    target = raw_dir / "queries.zip"
    if target.exists():
        return 0
    temporary = target.with_suffix(".zip.tmp")
    saved = []
    with zipfile.ZipFile(
        temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as archive:
        for directory in (raw_dir / "queries").glob("*/*"):
            if not valid_raw(directory) or any(
                ((directory / n).exists() for n in SOURCE_PAYLOAD_NAMES)
            ):
                continue
            for path in directory.rglob("*"):
                if not path.is_file() or path.name not in (
                    "query.json",
                    "cells.json",
                    "cells.json.gz",
                ):
                    continue
                content = path.read_bytes()
                archive.writestr(
                    path.relative_to(raw_dir).as_posix(),
                    content,
                    compress_type=(
                        zipfile.ZIP_STORED if path.suffix == ".gz" else zipfile.ZIP_DEFLATED
                    ),
                )
                saved.append((path, hashlib.sha256(content).hexdigest(), len(content)))
    with zipfile.ZipFile(temporary) as archive:
        if archive.testzip() is not None:
            raise ValueError("Query archive failed CRC validation")
    temporary.replace(target)
    freed = -target.stat().st_size
    parents = set()
    for path, digest, size in saved:
        if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            path.unlink()
            freed += size
            parents.update((p for p in path.parents if p.is_relative_to(raw_dir / "queries")))
    for parent in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        try:
            parent.rmdir()
        except OSError:
            pass
    return max(0, freed)


def cache_main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_dir", type=Path)
    parser.add_argument(
        "--html", action="store_true", help="Compress archived HTML instead of normalized snapshots"
    )
    args = parser.parse_args(argv)
    freed = count = 0
    sources = args.raw_dir.rglob("*.html") if args.html else (args.raw_dir / "queries").glob("*/*")
    for source in sources:
        saved = cache_pack(source) if args.html else cache_compress(source)
        freed += saved
        count += bool(saved)
    print(f"Compressed {count:,} snapshots; saved {freed / 1024 ** 2:,.1f} MiB")


class Responses:
    """Share immutable JSON responses within one refresh, including across workers."""

    def __init__(self, directory):
        import threading

        self.directory = Path(directory)
        self.locks = [threading.Lock() for _ in range(64)]
        self.hits = self.misses = 0

    def get(self, client, endpoint, parameters):
        import json

        key = fingerprint(dict(endpoint=endpoint, parameters=parameters))
        path = self.directory / key[:2] / (key + ".json.gz")
        with self.locks[int(key[:2], 16) % len(self.locks)]:
            if path.exists():
                self.hits += 1
                return read_json(path)
            response = client.request("GET", endpoint, params=parameters).json()
            if not isinstance(response, dict) or response.get("success") is False:
                raise ValueError(f"Invalid dashboard response: {endpoint}")
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(
                gzip.compress(json.dumps(response).encode(), compresslevel=1, mtime=0)
            )
            temporary.replace(path)
            self.misses += 1
            return response


# Collect old-portal history until annual reports exhaust all-time controls.


def old_history_discover_years(directory, first, last, workers=4, delay=0.5):
    """Verify national financial years once before expanding to offices."""
    path = directory / "availability.json"
    if path.exists():
        saved = read_json(path)
        if saved.get("complete") and (saved["first"], saved["last"]) == (first, last):
            return saved
    local = threading.local()
    job = dict(state="", rto=None, parameters=dict(yAxis="financials"))

    def annual(year):
        saved = directory / "years" / f"{year}.json"
        if saved.exists():
            return (year, read_json(saved))
        for attempt in range(3):
            try:
                if not hasattr(local, "dashboard"):
                    local.dashboard = old_dashboard_Dashboard(PublicReport(delay))
                totals = local.dashboard.annual(job, year)
                break
            except (ValueError, RuntimeError, OSError):
                if hasattr(local, "dashboard"):
                    del local.dashboard
                if attempt == 2:
                    raise
        result = dict(
            totals=totals,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            source_url=OLD_DASHBOARD_URL,
        )
        write_json(saved, result)
        return (year, result)

    positive, times = ([], [])
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(annual, y) for y in range(first, last + 1)]
        for complete, future in enumerate(as_completed(futures), 1):
            year, control = future.result()
            if any((any(v) for v in control["totals"].values())):
                positive.append(year)
            times.append(control["fetched_at"])
            write_json(
                directory / "status.json",
                dict(complete=complete, planned=last - first + 1, current_year=year),
            )
    result = dict(
        first=first,
        last=last,
        old_years=dict(financials=sorted(positive)),
        source_url=OLD_DASHBOARD_URL,
        fetched_at=min(times),
        last_fetched_at=max(times),
        complete=True,
    )
    write_json(path, result)
    return result


def old_history_add(totals):
    result = {}
    for values in totals:
        for key, vector in values.items():
            result[key] = [a + b for a, b in zip(result.get(key, [0] * len(vector)), vector)]
    return result


def old_history_matches(totals, controls):
    return all((totals.get(key, [0] * len(vector)) == vector for key, vector in controls.items()))


def old_history_collect(dashboard, job, directory):
    dashboard.select(job["state"], job["rto"])
    first, last = (date.fromisoformat(job["period_start"]), date.fromisoformat(job["period_end"]))
    kind = job["parameters"]["yAxis"]
    children, annual, indexed_empty = ({}, {}, set())
    goal = dashboard.annual(job, 0)
    periods = []
    zero_checked = False
    exhausted = not any((any(vector) for vector in goal.values()))
    if exhausted:
        periods.append([first.isoformat(), last.isoformat()])

    def year_snapshot(year, refresh=False):
        root = directory / "years" / str(year)
        root.mkdir(parents=True, exist_ok=True)
        child = {
            **job,
            "range": False,
            "period_start": f"{year}-01-01",
            "period_end": min(date(year, 12, 31), last).isoformat(),
        }
        if (
            not refresh
            and valid_raw(root)
            and (not read_json(root / "query.json").get("provisional", False))
        ):
            meta = read_json(root / "query.json")
        else:
            meta = dashboard.collect(child, root)
            cache_compress(root)
            prune_snapshot(root, meta)
        children[year] = meta
        annual[year] = meta["annual_totals"]
        return meta

    for year in range(last.year + 1, date.today().year + 1) if not exhausted else ():
        annual[year] = dashboard.annual(job, year)
    for year in range(last.year, first.year - 1, -1) if not exhausted else ():
        control = job.get("year_index", {})
        if (
            control.get("complete")
            and control["first"] <= year <= control["last"]
            and (
                year
                not in control["old_years"].get(kind, range(control["first"], control["last"] + 1))
            )
        ):
            annual[year] = {key: [0] * len(vector) for key, vector in goal.items()}
            indexed_empty.add(year)
            periods.append(
                [
                    max(first, date(year, 1, 1)).isoformat(),
                    min(last, date(year, 12, 31)).isoformat(),
                ]
            )
            continue
        meta = year_snapshot(
            year, year == date.today().year or year in job.get("refresh_years", [])
        )
        empty = not any((v[-1] for v in meta["annual_totals"].values()))
        combined = old_history_add(annual.values())
        candidate = old_history_matches(combined, goal) or (empty and (not zero_checked))
        if not empty:
            zero_checked = False
        if candidate and year <= min(job.get("baseline_start_year", last.year), last.year):
            for known in list(annual):
                if known in indexed_empty:
                    continue
                latest = dashboard.annual(job, known)
                if known in children and latest != annual[known]:
                    year_snapshot(known, True)
                else:
                    annual[known] = latest
            for _ in range(3):
                current = date.today().year
                before = dashboard.annual(job, current)
                goal = dashboard.annual(job, 0)
                after = dashboard.annual(job, current)
                annual[current] = after
                if before == after and old_history_matches(old_history_add(annual.values()), goal):
                    exhausted = True
                    break
            zero_checked = empty
            if exhausted:
                if year > first.year:
                    periods.append([first.isoformat(), date(year - 1, 12, 31).isoformat()])
                break
    cells = []
    flags = {
        f"unavailable_all_time_{dimension}"
        for dimension in getattr(dashboard, "unavailable_controls", [])
    }
    for year, meta in sorted(children.items()):
        cells.extend(read_json(directory / "years" / str(year) / "cells.json"))
        periods.append(
            [max(first, date(year, 1, 1)).isoformat(), min(last, date(year, 12, 31)).isoformat()]
        )
        flags.update(meta.get("quality_flags", []))
    if any((c["column_name"][:4] < "1970" for c in cells)):
        flags.add("source_dates_before_ui_range")
    covered = old_history_add(annual.values())
    residual = {
        k: [a - b for a, b in zip(goal[k], covered.get(k, [0] * len(goal[k])))] for k in goal
    }
    if not exhausted:
        flags.add("all_time_control_not_exhausted_within_requested_years")
    content = json.dumps(cells) + "\n"
    (directory / "cells.json").write_text(content)
    times = [m["fetched_at"] for m in children.values()]
    meta = dict(
        complete=True,
        source="old_dashboard",
        source_url=OLD_DASHBOARD_URL,
        normalization_version=2,
        parameters=job["parameters"],
        metrics=list(OLD_DASHBOARD_KINDS[kind].values()),
        replacement_periods=periods,
        fetched_at=min(times) if times else datetime.now(timezone.utc).isoformat(),
        last_fetched_at=max(times) if times else None,
        all_time_controls=goal,
        annual_controls={str(y): v for y, v in annual.items()},
        all_time_exhausted=exhausted,
        year_snapshots={
            str(y): dict(fetched_at=m["fetched_at"], cells_sha256=m["cells_sha256"])
            for y, m in children.items()
        },
        unallocated_all_time=residual,
        quality_flags=sorted(flags),
        monthly_coverage="complete",
        cell_count=len(cells),
        count_sum=sum((c["count"] for c in cells)),
        cells_sha256=hashlib.sha256(content.encode()).hexdigest(),
    )
    write_json(directory / "query.json", meta)
    return meta


# Historical registration controls and verified reuse of monthly cross-tabs.

HISTORY_PREFIX = "/analytics/publicdashboard/"
HISTORY_ARCHIVES = [
    "ACTIVE_COMPLIANT",
    "ACTIVE_NON_COMPLIANT",
    "PERMANENT_ARCHIVE",
    "TEMPORARY_ARCHIVE",
]
HISTORY_PAIRS = [
    ("vehicle_class", "owner_type"),
    ("manufacturer", "fuel"),
    ("vehicle_category", "emission_standard"),
]


def history_annual_counts(rows, counter, first, last):
    if not isinstance(rows, list):
        raise ValueError("Invalid annual registration index")
    values = {}
    for row in rows:
        year = row.get("year")
        if type(year) is not int or not first <= year <= last or year in values:
            raise ValueError("Duplicate or out-of-range registration year")
        values[year] = dashboard_integer(row["registeredVehicleCount"])
    total = dashboard_integer(counter["totalTransactions"])
    if sum(values.values()) != total:
        raise ValueError("Historical index does not match registration control total")
    return {year: values.get(year, 0) for year in range(first, last + 1)}


def history_index(client, scope, first, last, directory):
    path = directory / f"{scope['state']}-{scope['rto']}.json"
    if path.exists():
        saved = read_json(path)
        if saved["first"] != first or saved["last"] != last:
            raise ValueError("History index belongs to another range")
        history_annual_counts(saved["rows"], saved["counter"], first, last)
        return saved
    params = dict(
        stateCode=scope["state"],
        rtoCode=scope["rto"],
        fromYear=first,
        toYear=last,
        timePeriod=0,
        calendarType=1,
        fitnessCheck=0,
        **dict(
            zip(
                ("archiveTypeAC", "archiveTypeANC", "archiveTypePA", "archiveTypeTA"),
                HISTORY_ARCHIVES,
            )
        ),
    )
    rows = client.request(
        "GET", HISTORY_PREFIX + "vahandashboard/durationWiseRegistrationTable", params=params
    ).json()
    counter = client.request(
        "GET", HISTORY_PREFIX + "vahan/registration/dashboardcount", params=params
    ).json()
    counts = history_annual_counts(rows, counter, first, last)
    saved = dict(
        first=first,
        last=last,
        scope=scope,
        parameters=params,
        rows=rows,
        counter=counter,
        counts={str(y): n for y, n in counts.items()},
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )
    write_json(path, saved)
    return saved


def history_attach(plan, indexes):
    if plan["archive_flags"] != sorted(HISTORY_ARCHIVES) or plan["filters"] or plan["split"]:
        raise ValueError("History index requires the unfiltered four-archive population")
    plan["registration_controls"] = {
        f"{s['state']}:{s['rto']}": indexes[f"{s['state']}:{s['rto']}"] for s in plan["scopes"]
    }
    plan["index_prune"] = bool(plan["axes"])
    plan.pop("plan_id", None)
    plan["query_count"] = sum((1 for _ in jobs(plan)))
    plan["plan_id"] = fingerprint(plan)
    return plan


def history_zero_control(plan, job):
    if job.get("measure") or not plan.get("registration_controls"):
        return None
    control = plan["registration_controls"][f"{job['state']}:{job['rto']}"]
    counts = control["counts"]
    if all((k in control for k in ("rows", "counter", "first", "last"))):
        counts = {
            str(y): n
            for y, n in history_annual_counts(
                control["rows"], control["counter"], control["first"], control["last"]
            ).items()
        }
    years = range(int(job["period_start"][:4]), int(job["period_end"][:4]) + 1)
    if all((str(y) in counts and counts[str(y)] == 0 for y in years)):
        return control
    return None


def history_save(job, directory, cells, provenance):
    directory.mkdir(parents=True, exist_ok=True)
    content = (json.dumps(cells) + "\n").encode()
    (directory / "cells.json.gz").write_bytes(gzip.compress(content, compresslevel=1, mtime=0))
    (directory / "cells.json").unlink(missing_ok=True)
    metadata = dict(
        complete=True,
        parameters=job["parameters"],
        metrics=job.get("zero_metrics", [LEGACY_METRICS[job["parameters"]["yAxis"]]]),
        fetched_at=provenance["fetched_at"],
        provenance=provenance,
        cell_count=len(cells),
        count_sum=sum((c["count"] for c in cells)),
        cells_sha256=hashlib.sha256(content).hexdigest(),
    )
    write_json(directory / "query.json", metadata)


def history_project(path, manifest):
    """Return five marginals only when every monthly population agrees."""
    metadata = pl.read_parquet_metadata(path)
    coverage = json.loads(metadata["coverage"])
    filters = json.loads(metadata["population_filters"])
    if not coverage["plan_complete"] or json.loads(metadata["varying_filter_columns"]):
        raise ValueError("Incomplete or varying monthly source population")
    if filters.get("filter_archive_statuses") != HISTORY_ARCHIVES or any(
        (v for k, v in filters.items() if k != "filter_archive_statuses")
    ):
        raise ValueError("Monthly source population differs from legacy population")
    frame = pl.read_parquet(path)
    if frame["period_granularity"].unique().to_list() != ["monthly"] or frame[
        "geographic_level"
    ].unique().to_list() != ["rto"]:
        raise ValueError("Expected monthly office cross-tabs")
    keys = ["state_code", "rto_code", "rto_name", "period_start", "period_end"]
    with Path(manifest).open() as stream:
        lineage = [json.loads(line) for line in stream]
    marginals, controls = ([], [])
    for row, column in HISTORY_PAIRS:
        source = frame.filter(
            (pl.col("row_dimension") == row) & (pl.col("column_dimension") == column)
        )
        aliases = dict(
            vehicle_class="class",
            manufacturer="maker",
            vehicle_category="category",
            owner_type="owner",
            fuel="fuel",
            emission_standard="norms",
        )
        records = [
            dict(
                state_code=j["state"],
                rto_code=int(j["rto"]),
                rto_name=j["rto_name"],
                period_start=date.fromisoformat(j["period_start"]),
                period_end=date.fromisoformat(j["period_end"]),
                registrations=j["count_sum"],
            )
            for j in lineage
            if j["parameters"]["yAxis"] == AXES[aliases[row]]
            and j["parameters"]["xAxis"] == AXES[aliases[column]]
        ]
        totals = pl.DataFrame(
            records, schema={**{k: frame.schema[k] for k in keys}, "registrations": pl.Int64}
        ).sort(keys)
        actual = source.group_by(keys).agg(pl.col("registrations").sum())
        joined = totals.join(actual, on=keys, how="full", coalesce=True, suffix="_actual")
        if (
            totals.select(keys).is_duplicated().any()
            or joined.filter(
                pl.col("registrations").is_null()
                | (pl.col("registrations") != pl.col("registrations_actual").fill_null(0))
            ).height
        ):
            raise ValueError("Monthly source cells disagree with query lineage")
        if not records or (controls and (not totals.equals(controls[0]))):
            raise ValueError("Monthly source pivots have different populations")
        controls.append(totals)
        for dimension, value in [(row, "row_value"), (column, "column_value")]:
            if dimension not in LEGACY_DIMENSION_METRICS:
                continue
            marginal = source.group_by(keys + [value]).agg(pl.col("registrations").sum())
            marginals.append(
                marginal.select(
                    pl.col("state_code").alias("State"),
                    pl.col("rto_code").alias("RTO"),
                    pl.col("rto_name").alias("RTO Name"),
                    pl.col("period_start").dt.year().cast(pl.Int64).alias("Year"),
                    pl.col("period_start").dt.month().cast(pl.Int64).alias("Month"),
                    pl.lit(LEGACY_DIMENSION_METRICS[dimension]).alias("Metric"),
                    pl.col(value).alias("Name"),
                    pl.col("registrations").alias("Count"),
                )
            )
    return (pl.concat(marginals), controls[0])


class history_MonthlyReuse:

    def __init__(self, directory, manifests, indexes):
        self.directory, self.manifests, self.indexes, self.frames = (
            directory,
            manifests,
            indexes,
            {},
        )
        self.proofs = {}

    def year(self, year):
        if year not in self.frames:
            path = self.directory / f"{year}.parquet"
            if not path.exists() or year >= date.today().year:
                self.frames[year] = None
            else:
                try:
                    manifest = self.manifests / f"{year}.parquet.queries.jsonl"
                    times = [json.loads(line)["fetched_at"] for line in manifest.open()]
                    if not times:
                        raise ValueError("Missing source query lineage")
                    frame, controls = history_project(path, manifest)
                    self.proofs[year] = dict(
                        path=str(path),
                        sha256=checksum(path),
                        fetched_at=min(times),
                        last_fetched_at=max(times),
                    )
                    valid = []
                    for (state, rto), group in controls.group_by(["state_code", "rto_code"]):
                        control = self.indexes.get(f"{state}:{rto}")
                        if (
                            control
                            and group["period_start"].dt.month().n_unique() == 12
                            and (group["registrations"].sum() == control["counts"].get(str(year)))
                        ):
                            valid.append((pl.col("State") == state) & (pl.col("RTO") == rto))
                    self.frames[year] = frame.filter(pl.any_horizontal(valid)) if valid else None
                except (OSError, ValueError, KeyError):
                    self.frames[year] = None
        return self.frames[year]

    def cells(self, job):
        result = []
        for year in range(int(job["period_start"][:4]), int(job["period_end"][:4]) + 1):
            frame = self.year(year)
            if frame is None:
                return None
            subset = frame.filter(
                (pl.col("State") == job["state"])
                & (pl.col("RTO") == int(job["rto"]))
                & (pl.col("Metric") == LEGACY_METRICS[job["parameters"]["yAxis"]])
            )
            if not subset.height:
                control = self.indexes[f"{job['state']}:{job['rto']}"]
                if control["counts"].get(str(year)) != 0:
                    return None
            result.extend(
                (
                    dict(
                        row_name=r["Name"],
                        column_name=f"{year}-{date(year, r['Month'], 1):%b}",
                        count=r["Count"],
                    )
                    for r in subset.iter_rows(named=True)
                )
            )
        return result

    def provenance(self, job):
        proofs = [
            self.proofs[y]
            for y in range(int(job["period_start"][:4]), int(job["period_end"][:4]) + 1)
        ]
        return dict(
            transformation="validated_monthly_marginals",
            source_files=proofs,
            fetched_at=min((p["fetched_at"] for p in proofs)),
            last_fetched_at=max((p["last_fetched_at"] for p in proofs)),
        )


def history_prune_empty_jobs(plan):
    """Represent verified empty year ranges once instead of issuing five pivots."""
    base = {k: v for k, v in plan.items() if k != "index_prune"}
    for job in jobs(base):
        if history_zero_control(base, job) is None:
            yield job
    for scope in plan["scopes"]:
        control = plan["registration_controls"][f"{scope['state']}:{scope['rto']}"]
        counts = history_annual_counts(
            control["rows"], control["counter"], control["first"], control["last"]
        )
        empty = [
            y for y in range(int(plan["start"][:4]), int(plan["end"][:4]) + 1) if counts.get(y) == 0
        ]
        spans = []
        for year in empty:
            if spans and spans[-1][1] == year - 1:
                spans[-1][1] = year
            else:
                spans.append([year, year])
        for first, last in spans:
            start, stop = (
                date(first, 1, 1),
                min(date(last, 12, 31), date.fromisoformat(plan["end"])),
            )
            subset = {
                **base,
                "scopes": [scope],
                "axes": [(AXES["class"], AXES["month"])],
                "dashboard": [],
            }
            job = next(_jobs(subset, [(start, stop)]))
            job.update(source="registration_zero", zero_metrics=sorted(LEGACY_METRICS.values()))
            job["query_id"] = fingerprint(
                {k: v for k, v in job.items() if k not in ("query_id", "rto_name")}
            )
            yield job


def history_discover_bounds(client, directory, end, workers=4):
    """Find source-reported history independently for registrations and services."""
    path = directory / "bounds.json"
    if path.exists() and read_json(path).get("normalization_version") == 2:
        return read_json(path)
    from concurrent.futures import ThreadPoolExecutor, as_completed

    lower = 1600
    params = dict(
        stateCode="",
        rtoCode=0,
        fromYear=lower,
        toYear=end,
        timePeriod=0,
        calendarType=1,
        fitnessCheck=0,
        **dict(
            zip(
                ("archiveTypeAC", "archiveTypeANC", "archiveTypePA", "archiveTypeTA"),
                HISTORY_ARCHIVES,
            )
        ),
    )
    rows = client.request(
        "GET", HISTORY_PREFIX + "vahandashboard/durationWiseRegistrationTable", params=params
    ).json()
    counter = client.request(
        "GET", HISTORY_PREFIX + "vahan/registration/dashboardcount", params=params
    ).json()
    counts = history_annual_counts(rows, counter, lower, end)
    positive = [y for y, n in counts.items() if n]
    if not positive:
        raise ValueError("Cannot discover registration history")
    first = min(positive)
    write_json(
        directory / "registration-bounds.json", dict(parameters=params, rows=rows, counter=counter)
    )

    def year_control(year):
        saved = directory / "service-years" / f"{year}.json"
        result = read_json(saved) if saved.exists() else {}
        if result and (
            "chart" not in result["transactions"]
            or "receipt_series_length" in result["transactions"]
        ):
            return (year, result)
        c = PublicReport(client.delay, client.attempts)
        query = dict(stateCode="", rtoCode=0, fromYear=year, toYear=year, timePeriod=0)
        for measure, endpoint in [
            ("permits", "permit/dashboardcount"),
            ("receipts", "top5chartRevenueFee"),
            ("transactions", "top5TransactionStateRto"),
        ]:
            if measure in result:
                continue
            payload = c.request("GET", DASHBOARD_PREFIX + endpoint, params=query).json()
            total = (
                dashboard_integer(payload["totalPermit"])
                if measure == "permits"
                else sum(dashboard_distribution(payload).values())
            )
            result[measure] = dict(control=total, parameters=query, response=payload)
            if not total and measure != "permits":
                graph = "revenueFeeLineChart" if measure == "receipts" else "transactionLineChart"
                chart = c.request("GET", DASHBOARD_PREFIX + graph, params=query).json()
                result[measure]["chart"] = chart
                result[measure]["nonzero_chart"] = any(
                    (dashboard_integer(v) for v in chart.get(str(year), []))
                )
        transaction = result["transactions"]
        if "chart" in transaction:
            if "chart" not in result["receipts"]:
                result["receipts"]["chart"] = c.request(
                    "GET", DASHBOARD_PREFIX + "revenueFeeLineChart", params=query
                ).json()
            prefix = len(result["receipts"]["chart"].get(str(year), []))
            values = transaction["chart"].get(str(year), [])
            transaction["receipt_series_length"] = prefix
            transaction["nonzero_chart"] = (
                any((dashboard_integer(v) for v in values[prefix:]))
                if prefix <= 12 and prefix <= len(values) <= prefix + 12
                else True
            )
        write_json(saved, result)
        return (year, result)

    available = {m: [] for m in ("permits", "receipts", "transactions")}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(year_control, y) for y in range(lower, end + 1)]
        for complete, future in enumerate(as_completed(futures), 1):
            year, result = future.result()
            write_json(
                directory / "status.json",
                dict(
                    phase="service_years",
                    complete=complete,
                    planned=end - lower + 1,
                    current_year=year,
                ),
            )
            for measure, values in result.items():
                if values["control"] or values.get("nonzero_chart"):
                    available[measure].append(year)
    result = dict(
        normalization_version=2,
        registrations=first,
        services={m: sorted(ys) for m, ys in available.items()},
        source_lower_bound=lower,
        source_reported_pre1970_records=sum((n for y, n in counts.items() if y < 1970)),
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )
    write_json(path, result)
    return result


# File checksums


def checksum(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
