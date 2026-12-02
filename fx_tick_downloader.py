#!/usr/bin/env python3
"""
Resumable monthly FX tick downloader for the public Dukascopy feed, using the
dukascopy-node CLI.

Downloads bid/ask ticks (with bid/ask volumes, in millions) one month at a
time. Each month is validated, gzip-compressed, written durably and recorded
in a per-pair manifest.json. Re-running resumes where the last run stopped.

How a month is handled:
- The manifest records the UTC range each month file is complete for
  (covered_from / covered_to). A month is skipped only when that range covers
  what the current run asks for, so partial months (the current month, or a
  run with a mid-month --start-date / --end-date) are downloaded again later
  instead of being kept as they are.
- Data newer than --settle-hours is never counted as covered, because the
  provider may not have published the most recent hours yet.
- Ticks with unusable prices or timestamps are dropped and counted rather than
  failing the month; the month fails only if more than --max-bad-tick-ratio of
  its ticks are bad.
- Weekday trading hours with no ticks are reported as suspected gaps. Their
  cached responses are cleared and fetched again once (--gap-retries) before
  the month is saved; hours that stay empty are listed in the manifest.

Important:
- Dukascopy EUR/USD tick history starts on 2003-05-04, not 1996. Months before
  an instrument's first tick are skipped automatically.
- This is a provider-specific quote feed, not a consolidated global FX tape.
- Use the same provider/feed consistently in a given research dataset.

Requirements: Python 3.8+, Node.js 20+ and npm. dukascopy-node is installed
once into <output>/.tools; Node and npm are called by full path, so this also
works on Windows.

Examples:
  python fx_tick_downloader.py --install-browser             # once, for WAF challenges
  python fx_tick_downloader.py --pairs EURUSD,GBPUSD          # all finished months
  python fx_tick_downloader.py --include-current-month        # plus the month so far
  python fx_tick_downloader.py --retry-gaps --verify-existing # re-check the archive

Exit codes: 0 every scheduled month is done; 1 at least one month failed (or
the run stopped after too many failures in a row); 2 setup or usage error;
130 interrupted.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import difflib
import gzip
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
import zlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Set, TextIO, Tuple, TypeVar
from urllib.parse import unquote

DUKASCOPY_NODE_VERSION = "1.51.1"
MIN_NODE_MAJOR = 20  # dukascopy-node's declared engine requirement
MANIFEST_SCHEMA_VERSION = 2

DEFAULT_START = "2003-05-04"
DEFAULT_MONTH_PAUSE_SECONDS = 3.0
DEFAULT_BATCH_PAUSE_MS = 2000
DEFAULT_REQUEST_INTERVAL_MS = 500
DEFAULT_SETTLE_HOURS = 6.0
DEFAULT_MAX_BAD_TICK_RATIO = 0.001
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3

UTC = timezone.utc
ONE_HOUR = timedelta(hours=1)
ONE_DAY = timedelta(days=1)

# Files written by older versions of this script have no recorded coverage.
# Their first/last tick must lie this close to the month edges for the file to
# count as a whole month. FX is closed from about Friday 21:00 to Sunday 21:00
# UTC, so up to ~2 days without ticks at a month edge is normal.
LEGACY_EDGE_TOLERANCE = timedelta(days=3)

# (month, day) pairs skipped by gap detection: closed or early-close sessions.
HOLIDAYS = frozenset({(12, 24), (12, 25), (12, 26), (12, 31), (1, 1)})

MAX_GAP_RANGES_IN_MANIFEST = 500
MAX_BAD_TICK_SAMPLES = 5

EXIT_OK = 0
EXIT_MONTHS_FAILED = 1
EXIT_SETUP_ERROR = 2
EXIT_INTERRUPTED = 130

# Outcomes of handle_month() that started a download (for --max-months and
# the consecutive-failure counter).
DOWNLOAD_OUTCOMES = frozenset({"downloaded", "no_data", "kept_existing", "failed"})
SUCCESS_OUTCOMES = frozenset({"downloaded", "no_data", "kept_existing"})

T = TypeVar("T")


class SetupError(Exception):
    """A problem that stops the run before any month is attempted."""


class MonthError(Exception):
    """A month could not be completed. It is tried again on the next run."""


class DataError(MonthError):
    """Downloaded or stored tick data failed validation."""


class CorruptFileError(Exception):
    """An existing month file cannot be read back."""


# --------------------------------------------------------------------------
# Dates and times
# --------------------------------------------------------------------------

def month_start(d: date) -> date:
    return date(d.year, d.month, 1)


def next_month(d: date) -> date:
    if d.month == 12:
        return date(d.year + 1, 1, 1)
    return date(d.year, d.month + 1, 1)


def month_iter(start: date, end_exclusive: date) -> Iterator[Tuple[date, date]]:
    cursor = month_start(start)
    while cursor < end_exclusive:
        nxt = next_month(cursor)
        lo = max(cursor, start)
        hi = min(nxt, end_exclusive)
        if lo < hi:
            yield lo, hi
        cursor = nxt


def utc_midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def floor_day(dt: datetime) -> datetime:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def ceil_day(dt: datetime) -> datetime:
    day = floor_day(dt)
    return day if day == dt else day + ONE_DAY


def to_iso(dt: datetime) -> str:
    """Format like JavaScript's Date.toISOString(), e.g. 2024-01-05T13:00:00.000Z."""
    dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


# --------------------------------------------------------------------------
# Durable file writes
# --------------------------------------------------------------------------

def fsync_directory(path: Path) -> None:
    """Make a rename inside `path` survive a power loss (POSIX only)."""
    if os.name == "nt":
        return  # Windows cannot open directories for fsync; NTFS journals renames.
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_text_durably(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".part")
    with open(temp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temp, path)
    fsync_directory(path.parent)


def write_gzip_durably(path: Path, fill: Callable[[TextIO], T]) -> T:
    """Write a gzip text file through `fill`, flushed to disk before returning."""
    try:
        with open(path, "wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=1, mtime=0) as gz:
                with io.TextIOWrapper(gz, encoding="utf-8", newline="") as text:
                    result = fill(text)
            raw.flush()
            os.fsync(raw.fileno())
        return result
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def remove_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def remove_temp_files(final_gz: Path) -> None:
    """Delete .part files left next to a month file by an interrupted run."""
    for leftover in final_gz.parent.glob(final_gz.name + "*.part"):
        leftover.unlink(missing_ok=True)


@contextlib.contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Hold an OS-level lock on `path`; it is released even if the process dies."""
    handle = open(path, "a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SetupError(
                f"Another download run is already using {path.parent} (lock file "
                f"{path.name}). Wait for it to finish, or stop it, and try again."
            ) from None
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


# --------------------------------------------------------------------------
# Tick validation
# --------------------------------------------------------------------------

@dataclass
class TickStats:
    fields: List[str] = field(default_factory=list)
    rows: int = 0
    first_ts: str = ""
    last_ts: str = ""
    dropped: Dict[str, int] = field(default_factory=dict)
    crossed_kept: int = 0
    samples: List[str] = field(default_factory=list)
    hour_counts: Dict[str, int] = field(default_factory=dict)  # "YYYY-MM-DDTHH" -> ticks

    @property
    def dropped_total(self) -> int:
        return sum(self.dropped.values())

    @property
    def bad_ratio(self) -> float:
        seen = self.rows + self.dropped_total
        return self.dropped_total / seen if seen else 0.0


def scan_ticks(lines: Iterable[str], out: Optional[TextIO], lo_iso: str, hi_iso: str,
               keep_crossed: bool) -> TickStats:
    """
    Validate a tick CSV stream, writing the rows that pass to `out` (if given).

    Bad rows are dropped and counted. Timestamps going backwards mean the file
    itself is broken, so that raises DataError instead.
    """
    reader = csv.reader(lines)
    header = next(reader, None)
    if not header:
        raise DataError("CSV has no header")
    names = [name.strip().lower() for name in header]

    def column(*candidates: str) -> Optional[int]:
        for candidate in candidates:
            if candidate in names:
                return names.index(candidate)
        return None

    ts_i = column("timestamp", "datetime", "date")
    ask_i = column("askprice", "ask")
    bid_i = column("bidprice", "bid")
    if ts_i is None or ask_i is None or bid_i is None:
        raise DataError(f"unexpected CSV columns {header}; expected timestamp, askPrice and bidPrice")

    stats = TickStats(fields=list(header))
    writer = csv.writer(out) if out is not None else None
    if writer is not None:
        writer.writerow(header)

    def drop(reason: str, line_no: int, row: List[str]) -> None:
        stats.dropped[reason] = stats.dropped.get(reason, 0) + 1
        if len(stats.samples) < MAX_BAD_TICK_SAMPLES:
            stats.samples.append(f"line {line_no}: {reason}: {','.join(row)[:120]}")

    width = len(header)
    hour_counts = stats.hour_counts
    isfinite = math.isfinite
    prev_ts = ""
    rows = 0
    first_ts = last_ts = ""

    for line_no, row in enumerate(reader, start=2):
        if len(row) != width:
            if row:
                drop("malformed_row", line_no, row)
            continue
        ts = row[ts_i]
        # dukascopy-node's -df iso output is always Date.toISOString(): 24 chars, UTC.
        if len(ts) != 24 or ts[10] != "T" or ts[23] != "Z":
            drop("bad_timestamp", line_no, row)
            continue
        if ts < prev_ts:
            raise DataError(f"timestamps go backwards at line {line_no} ({prev_ts} then {ts})")
        prev_ts = ts
        if ts < lo_iso or ts >= hi_iso:
            drop("outside_range", line_no, row)
            continue
        try:
            ask = float(row[ask_i])
            bid = float(row[bid_i])
        except ValueError:
            drop("unparseable_price", line_no, row)
            continue
        if not (isfinite(ask) and isfinite(bid)):
            drop("non_finite_price", line_no, row)
            continue
        if ask <= 0 or bid <= 0:
            drop("non_positive_price", line_no, row)
            continue
        if ask < bid:
            if not keep_crossed:
                drop("crossed_quote", line_no, row)
                continue
            stats.crossed_kept += 1

        if writer is not None:
            writer.writerow(row)
        hour = ts[:13]
        hour_counts[hour] = hour_counts.get(hour, 0) + 1
        if not rows:
            first_ts = ts
        last_ts = ts
        rows += 1

    stats.rows, stats.first_ts, stats.last_ts = rows, first_ts, last_ts
    return stats


def compress_download(csv_path: Path, temp_gz: Path, lo_iso: str, hi_iso: str,
                      keep_crossed: bool) -> TickStats:
    # dukascopy-node writes an empty file (or none) when the range has no ticks.
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return TickStats()
    with csv_path.open("r", newline="", encoding="utf-8-sig") as src:
        return write_gzip_durably(
            temp_gz, lambda out: scan_ticks(src, out, lo_iso, hi_iso, keep_crossed))


def scan_month_file(gz_path: Path, lo_iso: str, hi_iso: str, keep_crossed: bool) -> TickStats:
    try:
        with gzip.open(gz_path, "rt", newline="", encoding="utf-8-sig") as src:
            return scan_ticks(src, None, lo_iso, hi_iso, keep_crossed)
    except (OSError, EOFError, zlib.error, UnicodeDecodeError, csv.Error, DataError) as exc:
        raise CorruptFileError(str(exc) or type(exc).__name__) from exc


def rewrite_month_file(gz_path: Path, temp_gz: Path, lo_iso: str, hi_iso: str,
                       keep_crossed: bool) -> TickStats:
    with gzip.open(gz_path, "rt", newline="", encoding="utf-8-sig") as src:
        return write_gzip_durably(
            temp_gz, lambda out: scan_ticks(src, out, lo_iso, hi_iso, keep_crossed))


# --------------------------------------------------------------------------
# Gap detection
# --------------------------------------------------------------------------

def is_expected_trading_hour(hour: datetime) -> bool:
    """Conservative: Monday 00:00 to Friday 20:00 UTC, minus holidays."""
    weekday = hour.weekday()
    if weekday >= 5:  # Saturday; Sunday's open time moves with US daylight saving
        return False
    if weekday == 4 and hour.hour >= 20:  # Friday's close moves with US daylight saving
        return False
    return (hour.month, hour.day) not in HOLIDAYS


def expected_hours(start: datetime, end: datetime) -> List[datetime]:
    hours = []
    hour = floor_hour(start)
    if hour < start:
        hour += ONE_HOUR
    while hour + ONE_HOUR <= end:
        if is_expected_trading_hour(hour):
            hours.append(hour)
        hour += ONE_HOUR
    return hours


def find_gap_hours(hour_counts: Dict[str, int], start: datetime, end: datetime) -> List[datetime]:
    return [h for h in expected_hours(start, end) if not hour_counts.get(f"{h:%Y-%m-%dT%H}")]


def gap_ranges(hours: Iterable[datetime]) -> List[List[str]]:
    ranges: List[List[datetime]] = []
    for hour in sorted(hours):
        if ranges and ranges[-1][1] == hour:
            ranges[-1][1] = hour + ONE_HOUR
        else:
            ranges.append([hour, hour + ONE_HOUR])
    return [[to_iso(a), to_iso(b)] for a, b in ranges]


def hours_from_ranges(ranges: Iterable[List[str]]) -> Set[datetime]:
    hours: Set[datetime] = set()
    for start, end in ranges:
        hour, stop = parse_iso(start), parse_iso(end)
        while hour < stop:
            hours.add(hour)
            hour += ONE_HOUR
    return hours


# --------------------------------------------------------------------------
# dukascopy-node cache (one JSON file per hour, named after the URL path)
# --------------------------------------------------------------------------

_CACHE_KEY = re.compile(r"^ticks/[^/]+/(\d{4})/(\d{1,2})/(\d{1,2})/(\d{1,2})$")


def cached_hour(path: Path) -> Optional[datetime]:
    if not path.name.endswith(".json"):
        return None
    match = _CACHE_KEY.match(unquote(path.name[:-len(".json")]))
    if not match:
        return None
    try:
        return datetime(*map(int, match.groups()), tzinfo=UTC)
    except ValueError:
        return None


def is_empty_dataset(path: Path) -> bool:
    try:
        if path.stat().st_size > 4096:
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and isinstance(data.get("times"), list) and not data["times"]


def purge_cached_hours(month_cache: Path, hours: Set[datetime]) -> int:
    """Delete cached responses for `hours` so dukascopy-node fetches them again."""
    if not hours or not month_cache.is_dir():
        return 0
    files = [(p, cached_hour(p)) for p in month_cache.glob("*.json")]
    removed = 0
    if any(hour is not None for _, hour in files):
        for path, hour in files:
            if hour in hours:
                path.unlink(missing_ok=True)
                removed += 1
    else:
        # Unrecognised cache naming (a newer dukascopy-node?): clear every
        # cached empty response instead. Weekend hours are re-fetched too.
        for path, _ in files:
            if is_empty_dataset(path):
                path.unlink(missing_ok=True)
                removed += 1
    return removed


def migrate_legacy_cache(cache_root: Path) -> None:
    """Move a flat cache from older versions into per-month folders."""
    moved = unknown = 0
    with os.scandir(cache_root) as entries:
        files = [Path(e.path) for e in entries if e.is_file()]
    for path in files:
        hour = cached_hour(path)
        if hour is None:
            unknown += 1
            continue
        month_dir = cache_root / f"{hour:%Y-%m}"
        month_dir.mkdir(exist_ok=True)
        os.replace(path, month_dir / path.name)
        moved += 1
    if moved:
        logging.info("Moved %d cached responses from the old flat cache into per-month folders.", moved)
    if unknown:
        logging.warning("%d unrecognised files left in %s; they are not used and can be deleted.",
                        unknown, cache_root)


# --------------------------------------------------------------------------
# Node.js / dukascopy-node setup
# --------------------------------------------------------------------------

@dataclass
class Toolchain:
    node: str
    package_dir: Path
    cli_js: Path


_INSTRUMENT_INFO_JS = r"""
const pkg = process.argv[2];
const md = require(pkg).instrumentMetaData;
let browser = null;
try {
  const pw = require(require.resolve("playwright-core", { paths: [pkg] }));
  browser = require("fs").existsSync(pw.chromium.executablePath());
} catch (e) {}
const instruments = {};
for (const [key, v] of Object.entries(md)) {
  instruments[key] = { name: v.name, code: v.code, first_tick: v.startHourForTicks };
}
process.stdout.write(JSON.stringify({ instruments, browser }));
"""


def installed_version(package_dir: Path) -> Optional[str]:
    try:
        return json.loads((package_dir / "package.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        return None


def prepare_toolchain(tool_dir: Path) -> Toolchain:
    # Run node.exe / npm.cmd by full path: on Windows, subprocess cannot find
    # .cmd shims such as npx.cmd from a bare name.
    node = shutil.which("node")
    if node is None:
        raise SetupError(f"Node.js {MIN_NODE_MAJOR} or newer is required, but `node` is not on PATH.")
    version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip()
    match = re.match(r"v?(\d+)\.", version)
    if not match or int(match.group(1)) < MIN_NODE_MAJOR:
        raise SetupError(f"dukascopy-node {DUKASCOPY_NODE_VERSION} needs Node.js {MIN_NODE_MAJOR} or "
                         f"newer; found {version or 'an unknown version'}.")

    package_dir = tool_dir / "node_modules" / "dukascopy-node"
    if installed_version(package_dir) != DUKASCOPY_NODE_VERSION:
        npm = shutil.which("npm")
        if npm is None:
            raise SetupError("npm is not on PATH; it is needed once to install dukascopy-node.")
        tool_dir.mkdir(parents=True, exist_ok=True)
        logging.info("Installing dukascopy-node@%s into %s", DUKASCOPY_NODE_VERSION, tool_dir)
        result = subprocess.run([npm, "install", "--prefix", str(tool_dir), "--no-audit", "--no-fund",
                                 "--loglevel=error", f"dukascopy-node@{DUKASCOPY_NODE_VERSION}"])
        if result.returncode != 0 or installed_version(package_dir) != DUKASCOPY_NODE_VERSION:
            raise SetupError(f"Installing dukascopy-node@{DUKASCOPY_NODE_VERSION} failed "
                             f"(npm exit code {result.returncode}).")

    cli_js = package_dir / "dist" / "cli" / "index.js"
    if not cli_js.is_file():
        raise SetupError(f"dukascopy-node CLI not found at {cli_js}; delete {tool_dir} and rerun.")
    logging.info("Using Node.js %s and dukascopy-node %s", version, DUKASCOPY_NODE_VERSION)
    return Toolchain(node=node, package_dir=package_dir, cli_js=cli_js)


def load_instrument_info(tc: Toolchain, tool_dir: Path) -> Tuple[Dict[str, dict], Optional[bool]]:
    script = tool_dir / "instrument_info.js"
    script.write_text(_INSTRUMENT_INFO_JS, encoding="utf-8")
    result = subprocess.run([tc.node, str(script), str(tc.package_dir)],
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise SetupError(f"Could not read instrument metadata from dukascopy-node: {result.stderr.strip()}")
    info = json.loads(result.stdout)
    return info["instruments"], info["browser"]


def install_browser(tc: Toolchain) -> None:
    logging.info("Installing the headless browser dukascopy-node uses to pass WAF challenges...")
    if subprocess.run([tc.node, str(tc.cli_js), "--install-browser"]).returncode != 0:
        hint = " On Linux, system libraries may be missing: add --with-deps (needs admin rights)." \
            if sys.platform.startswith("linux") else ""
        raise SetupError(f"Browser install failed. Run `{tc.node} {tc.cli_js} --install-browser` "
                         f"to see why.{hint}")


def resolve_pairs(raw: str, instruments: Dict[str, dict]) -> List[str]:
    pairs: List[str] = []
    for item in raw.split(","):
        if not item.strip():
            continue
        key = re.sub(r"[^0-9a-z]", "", item.lower())  # EUR/USD, eur-usd, EURUSD -> eurusd
        if key not in instruments:
            close = difflib.get_close_matches(key, list(instruments), n=3)
            hint = f" Did you mean {', '.join(close)}?" if close else ""
            raise SetupError(f"Unknown Dukascopy instrument {item.strip()!r}.{hint}")
        if key not in pairs:
            pairs.append(key)
    if not pairs:
        raise SetupError("At least one pair is required.")
    return pairs


# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------

def manifest_description(pair: str, info: dict) -> dict:
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "dataset": "Dukascopy historical FX ticks",
        "provider": f"Dukascopy public feed via dukascopy-node {DUKASCOPY_NODE_VERSION}",
        "instrument": pair,
        "instrument_name": info["name"],
        "instrument_first_tick_utc": info["first_tick"],
        "timestamp_timezone": "UTC",
        "notes": [
            "Provider-specific OTC FX quotes; not a consolidated global market tape.",
            f"{info['name']} tick history starts at {info['first_tick']} according to "
            f"dukascopy-node's instrument metadata.",
            "Timestamps are UTC ISO 8601 with milliseconds. Volumes are in millions.",
            "covered_from/covered_to is the UTC range a month file is complete for. "
            "'partial' months are downloaded again when a later run needs more of the month.",
            "suspected_gaps lists weekday trading hours (Mon 00:00 to Fri 20:00 UTC, excluding "
            "Dec 24-26, Dec 31 and Jan 1) that had no ticks even after a retry. They can be "
            "genuine provider gaps. Missing weekend and holiday data is normal.",
            "dropped_ticks counts rows removed for unusable prices or timestamps; "
            "crossed_quote_policy says whether ask < bid quotes were kept.",
        ],
    }


def load_manifest(path: Path, pair: str, info: dict) -> dict:
    data = None
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("completed_months", {}), dict):
                raise ValueError("unexpected structure")
        except ValueError as exc:  # includes JSON and UTF-8 decode errors
            backup = path.with_name(f"manifest.corrupt-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json")
            os.replace(path, backup)
            logging.warning("Manifest %s is unreadable (%s); moved it to %s. Existing month files "
                            "will be verified again as they come up.", path, exc, backup.name)
            data = None
    manifest = data or {}
    manifest.setdefault("created_utc", now_iso())
    manifest.setdefault("completed_months", {})
    manifest.setdefault("failed_months", {})
    manifest.update(manifest_description(pair, info))
    return manifest


def save_manifest(path: Path, manifest: dict) -> None:
    manifest["updated_utc"] = now_iso()
    for key in ("completed_months", "failed_months"):
        manifest[key] = dict(sorted(manifest[key].items()))
    write_text_durably(path, json.dumps(manifest, indent=2) + "\n")


def covers(entry: dict, need_from: datetime, need_to: datetime) -> bool:
    try:
        return parse_iso(entry["covered_from"]) <= need_from and parse_iso(entry["covered_to"]) >= need_to
    except (KeyError, TypeError, ValueError):
        return False


def has_gaps(entry: dict) -> bool:
    return entry.get("status") == "no_data" or (entry.get("suspected_gap_hours") or 0) > 0


def describe_entry(entry: dict) -> str:
    if entry.get("status") == "no_data":
        return "no data"
    gaps = entry.get("suspected_gap_hours")
    gap_text = "gaps not checked" if gaps is None else f"{gaps} suspected gap hour(s)"
    return f"{entry.get('status')}, {entry.get('rows', 0):,} ticks, {gap_text}"


def infer_coverage(first_ts: str, last_ts: str, month_lo: datetime, month_hi: datetime,
                   first_tick: datetime, written_at: datetime, settle: timedelta) -> Tuple[datetime, datetime]:
    """Best guess at what an old month file (no recorded coverage) is complete for."""
    first, last = parse_iso(first_ts), parse_iso(last_ts)
    start_edge = max(month_lo, first_tick)
    covered_from = month_lo if first - start_edge <= LEGACY_EDGE_TOLERANCE else floor_day(first)
    covered_to = month_hi if month_hi - last <= LEGACY_EDGE_TOLERANCE else floor_day(last) + ONE_DAY
    # Nothing newer than (write time - settle) can be trusted, e.g. a current
    # month saved by an older --include-current-month run.
    covered_to = min(covered_to, written_at - settle)
    return covered_from, max(covered_from, covered_to)


# --------------------------------------------------------------------------
# Per-pair processing
# --------------------------------------------------------------------------

class RunState:
    def __init__(self) -> None:
        self.counts: Counter = Counter()
        self.consecutive_failures = 0
        self._last_download_end: Optional[float] = None

    def pause_before_download(self, seconds: float) -> None:
        if self._last_download_end is None or seconds <= 0:
            return
        remaining = seconds - (time.monotonic() - self._last_download_end)
        if remaining > 0:
            time.sleep(remaining)

    def mark_download_done(self) -> None:
        self._last_download_end = time.monotonic()


class PairJob:
    def __init__(self, args: argparse.Namespace, tc: Toolchain, root: Path, pair: str,
                 info: dict, state: RunState) -> None:
        self.args = args
        self.tc = tc
        self.root = root
        self.pair = pair
        self.label = pair.upper()
        self.info = info
        self.state = state
        self.first_tick = parse_iso(info["first_tick"])
        self.settle = timedelta(hours=args.settle_hours)
        self.keep_crossed = args.crossed_quotes == "keep"
        self.pair_dir = root / "dukascopy" / self.label
        self.cache_root = self.pair_dir / "_cache"
        self.staging_root = self.pair_dir / "_staging"
        self.manifest_path = self.pair_dir / "manifest.json"
        self.manifest: dict = {}

    def prepare(self) -> None:
        self.pair_dir.mkdir(parents=True, exist_ok=True)
        # Leftovers from interrupted runs, including dukascopy-node's own
        # *.part files. Safe to delete: the run lock is held.
        remove_tree(self.staging_root)
        if self.cache_root.is_dir():
            migrate_legacy_cache(self.cache_root)
        self.manifest = load_manifest(self.manifest_path, self.pair, self.info)

    def save(self) -> None:
        save_manifest(self.manifest_path, self.manifest)

    def month_file(self, lo: date) -> Path:
        return self.pair_dir / str(lo.year) / f"{self.label}_ticks_{lo:%Y-%m}.csv.gz"

    def commit_entry(self, key: str, entry: dict) -> None:
        self.manifest["completed_months"][key] = entry
        self.manifest["failed_months"].pop(key, None)
        self.save()

    def record_failure(self, key: str, exc: BaseException) -> None:
        previous = self.manifest["failed_months"].get(key) or {}
        self.manifest["failed_months"][key] = {
            "error": str(exc) or type(exc).__name__,
            "last_attempt_utc": now_iso(),
            "attempts": int(previous.get("attempts", 0)) + 1,
        }
        self.save()

    # -- one month ---------------------------------------------------------

    def handle_month(self, lo: date, hi: date) -> str:
        key = f"{lo:%Y-%m}"
        month_lo = utc_midnight(month_start(lo))
        month_hi = utc_midnight(next_month(lo))
        lo_dt, hi_dt = utc_midnight(lo), utc_midnight(hi)

        if hi_dt <= self.first_tick:
            return "before_history"
        need_from = max(lo_dt, floor_day(self.first_tick))
        need_to = min(hi_dt, datetime.now(UTC) - self.settle)
        if need_to <= need_from:
            logging.info("%s %s: nothing to do yet (data newer than %g hours is not downloaded "
                         "as final).", self.label, key, self.args.settle_hours)
            return "not_ready"

        final_gz = self.month_file(lo)
        final_gz.parent.mkdir(parents=True, exist_ok=True)
        remove_temp_files(final_gz)
        month_cache = self.cache_root / key

        existing = self.inspect_existing(key, final_gz, month_lo, month_hi)
        retry_gaps = self.args.retry_gaps and existing is not None and has_gaps(existing)
        if existing is not None and covers(existing, need_from, need_to) and not retry_gaps:
            logging.info("SKIP %s %s (%s)", self.label, key, describe_entry(existing))
            if not self.args.keep_cache:
                remove_tree(month_cache)
            return "skipped"

        # Never shrink what is already on disk: download the union of the
        # requested range and the existing file's coverage.
        dl_from, dl_to = lo, hi
        if existing is not None:
            dl_from = min(dl_from, parse_iso(existing["covered_from"]).date())
            dl_to = max(dl_to, ceil_day(parse_iso(existing["covered_to"])).date())
            if retry_gaps and existing.get("suspected_gaps"):
                purge_cached_hours(month_cache, hours_from_ranges(existing["suspected_gaps"]))
        return self.download_month(key, final_gz, month_lo, month_hi, dl_from, dl_to, existing)

    def inspect_existing(self, key: str, final_gz: Path, month_lo: datetime,
                         month_hi: datetime) -> Optional[dict]:
        """Return the manifest entry for a usable existing month, updating it if needed."""
        months = self.manifest["completed_months"]
        entry = months.get(key)
        if not isinstance(entry, dict):
            entry = None

        if entry is not None and entry.get("status") == "no_data":
            if not final_gz.exists() and "covered_from" in entry and "covered_to" in entry:
                return entry
            entry = None

        if not final_gz.exists():
            if key in months:
                logging.warning("%s %s: the manifest lists this month but its file is missing; "
                                "downloading it again.", self.label, key)
                del months[key]
                self.save()
            return None

        has_coverage = entry is not None and "covered_from" in entry and "covered_to" in entry
        if (has_coverage and not self.args.verify_existing
                and entry.get("gzip_bytes") == final_gz.stat().st_size):
            return entry

        # Files from older versions of this script (written without fsync, no
        # recorded coverage) and files whose size changed are read back once.
        written_at = datetime.fromtimestamp(final_gz.stat().st_mtime, UTC)
        if entry is not None and entry.get("downloaded_utc"):
            with contextlib.suppress(ValueError):
                written_at = parse_iso(entry["downloaded_utc"])
        logging.info("%s %s: verifying existing file %s", self.label, key, final_gz.name)
        lo_iso, hi_iso = to_iso(month_lo), to_iso(month_hi)
        try:
            stats = scan_month_file(final_gz, lo_iso, hi_iso, self.keep_crossed)
        except CorruptFileError as exc:
            self.quarantine(key, final_gz, str(exc))
            return None
        if stats.rows == 0:
            self.quarantine(key, final_gz, "no usable ticks")
            return None
        if stats.bad_ratio > self.args.max_bad_tick_ratio:
            self.quarantine(key, final_gz, f"{stats.dropped_total:,} bad ticks ({stats.bad_ratio:.3%})")
            return None
        if stats.dropped_total:
            temp = final_gz.with_name(final_gz.name + ".clean.part")
            stats = rewrite_month_file(final_gz, temp, lo_iso, hi_iso, self.keep_crossed)
            os.replace(temp, final_gz)
            fsync_directory(final_gz.parent)
            logging.warning("%s %s: removed %d bad tick(s) from the existing file: %s",
                            self.label, key, stats.dropped_total, stats.dropped)

        inferred = not has_coverage
        if has_coverage:
            covered_from, covered_to = parse_iso(entry["covered_from"]), parse_iso(entry["covered_to"])
            inferred = bool(entry.get("coverage_inferred"))
        else:
            covered_from, covered_to = infer_coverage(
                stats.first_ts, stats.last_ts, month_lo, month_hi, self.first_tick, written_at, self.settle)
        gaps = find_gap_hours(stats.hour_counts, max(covered_from, self.first_tick), covered_to)
        updated = self.data_entry(final_gz, stats, covered_from, covered_to, gaps, month_lo, month_hi,
                                  stamp_key="verified_utc", inferred=inferred,
                                  node_version=entry.get("dukascopy_node_version") if entry else None)
        if entry is not None and entry.get("downloaded_utc"):
            updated["downloaded_utc"] = entry["downloaded_utc"]
        months[key] = updated
        self.save()
        logging.info("%s %s: verified (%s)", self.label, key, describe_entry(updated))
        return updated

    def quarantine(self, key: str, final_gz: Path, reason: str) -> None:
        target = final_gz.with_name(f"{final_gz.name}.corrupt-{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
        os.replace(final_gz, target)
        self.manifest["completed_months"].pop(key, None)
        self.save()
        logging.warning("%s %s: existing file failed verification (%s); moved it to %s and "
                        "downloading the month again.", self.label, key, reason, target.name)

    def coverage_status(self, covered_from: datetime, covered_to: datetime,
                        month_lo: datetime, month_hi: datetime) -> str:
        full_from = max(month_lo, floor_day(self.first_tick))
        return "complete" if covered_from <= full_from and covered_to >= month_hi else "partial"

    def data_entry(self, final_gz: Path, stats: TickStats, covered_from: datetime,
                   covered_to: datetime, gaps: List[datetime], month_lo: datetime, month_hi: datetime,
                   *, stamp_key: str, inferred: bool = False,
                   node_version: Optional[str] = DUKASCOPY_NODE_VERSION) -> dict:
        entry = {
            "file": final_gz.relative_to(self.root).as_posix(),
            "status": self.coverage_status(covered_from, covered_to, month_lo, month_hi),
            "covered_from": to_iso(covered_from),
            "covered_to": to_iso(covered_to),
            "rows": stats.rows,
            "first_timestamp": stats.first_ts,
            "last_timestamp": stats.last_ts,
            "gzip_bytes": final_gz.stat().st_size,
            "dropped_ticks": dict(sorted(stats.dropped.items())),
            "crossed_quote_policy": self.args.crossed_quotes,
            "crossed_quotes_kept": stats.crossed_kept,
            "suspected_gap_hours": len(gaps),
            "suspected_gaps": gap_ranges(gaps)[:MAX_GAP_RANGES_IN_MANIFEST],
            stamp_key: now_iso(),
        }
        if node_version:
            entry["dukascopy_node_version"] = node_version
        if inferred:
            entry["coverage_inferred"] = True
        if stats.samples:
            entry["bad_tick_samples"] = stats.samples
        return entry

    def download_month(self, key: str, final_gz: Path, month_lo: datetime, month_hi: datetime,
                       dl_from: date, dl_to: date, existing: Optional[dict]) -> str:
        args = self.args
        month_cache = self.cache_root / key
        staging = self.staging_root / key
        work_gz = final_gz.with_name(final_gz.name + ".work.part")
        best_gz = final_gz.with_name(final_gz.name + ".best.part")
        lo_iso, hi_iso = to_iso(utc_midnight(dl_from)), to_iso(utc_midnight(dl_to))

        self.state.pause_before_download(args.month_pause)
        started = datetime.now(UTC)
        covered_from = utc_midnight(dl_from)
        covered_to = max(covered_from, min(utc_midnight(dl_to), started - self.settle))
        gap_from, gap_to = max(covered_from, self.first_tick), covered_to

        best: Optional[TickStats] = None
        best_gaps: List[datetime] = []
        try:
            for attempt in range(1 + args.gap_retries):
                if attempt:
                    cleared = purge_cached_hours(month_cache, set(best_gaps))
                    logging.info("%s %s: %d weekday hour(s) had no ticks; fetching them again "
                                 "(%d cached response(s) cleared).", self.label, key, len(best_gaps), cleared)
                try:
                    csv_path = self.run_cli(key, dl_from, dl_to, staging, month_cache)
                    stats = compress_download(csv_path, work_gz, lo_iso, hi_iso, self.keep_crossed)
                    if stats.bad_ratio > args.max_bad_tick_ratio:
                        raise DataError(
                            f"{stats.dropped_total:,} of {stats.rows + stats.dropped_total:,} ticks are "
                            f"unusable ({stats.bad_ratio:.3%}, limit {args.max_bad_tick_ratio:.3%}): "
                            f"{stats.dropped}. Examples: {stats.samples}. If ask < bid quotes are "
                            f"expected for this instrument, use --crossed-quotes keep.")
                except MonthError as exc:
                    if best is None:
                        raise
                    logging.warning("%s %s: fetching the gap hours again failed (%s); keeping the "
                                    "first download.", self.label, key, exc)
                    break
                finally:
                    remove_tree(staging)

                gaps = find_gap_hours(stats.hour_counts, gap_from, gap_to)
                if best is None or (len(gaps), -stats.rows) <= (len(best_gaps), -best.rows):
                    if stats.rows:
                        os.replace(work_gz, best_gz)
                    else:
                        best_gz.unlink(missing_ok=True)
                    best, best_gaps = stats, gaps
                if not gaps:
                    break

            assert best is not None
            if best.rows == 0:
                return self.record_no_data(key, month_cache, covered_from, covered_to,
                                           gap_from, gap_to, existing)

            if (existing is not None and existing.get("status") != "no_data"
                    and covers(existing, covered_from, covered_to)
                    and existing.get("suspected_gap_hours") is not None
                    and existing["suspected_gap_hours"] < len(best_gaps)):
                existing["last_gap_retry_utc"] = now_iso()
                self.commit_entry(key, existing)
                logging.info("%s %s: the new download has more gaps (%d) than the existing file (%d); "
                             "keeping the existing file.", self.label, key, len(best_gaps),
                             existing["suspected_gap_hours"])
                return "kept_existing"

            os.replace(best_gz, final_gz)
            fsync_directory(final_gz.parent)
        finally:
            self.state.mark_download_done()
            work_gz.unlink(missing_ok=True)
            best_gz.unlink(missing_ok=True)

        entry = self.data_entry(final_gz, best, covered_from, covered_to, best_gaps, month_lo, month_hi,
                                stamp_key="downloaded_utc")
        self.manifest["fields"] = best.fields
        self.commit_entry(key, entry)
        if not args.keep_cache:
            remove_tree(month_cache)

        log = logging.warning if best_gaps else logging.info
        log("%s %s %s: %s ticks | %s -> %s | %.2f MB | dropped %d | suspected gap hours %d",
            entry["status"].upper(), self.label, key, f"{best.rows:,}", best.first_ts, best.last_ts,
            entry["gzip_bytes"] / (1024 * 1024), best.dropped_total, len(best_gaps))
        return "downloaded"

    def record_no_data(self, key: str, month_cache: Path, covered_from: datetime, covered_to: datetime,
                       gap_from: datetime, gap_to: datetime, existing: Optional[dict]) -> str:
        if existing is not None and existing.get("status") != "no_data":
            raise MonthError("the download returned no ticks; keeping the existing file")
        expected = len(expected_hours(gap_from, gap_to))
        if expected and not self.args.accept_empty_months:
            raise MonthError(
                f"no ticks returned for a range with {expected} weekday trading hours. "
                "This is usually a provider or network problem, so the month will be tried "
                "again next run. If the provider really has no data here, rerun with "
                "--accept-empty-months.")
        self.commit_entry(key, {
            "file": None,
            "status": "no_data",
            "covered_from": to_iso(covered_from),
            "covered_to": to_iso(covered_to),
            "expected_trading_hours": expected,
            "checked_utc": now_iso(),
            "dukascopy_node_version": DUKASCOPY_NODE_VERSION,
        })
        if not self.args.keep_cache:
            remove_tree(month_cache)
        (logging.warning if expected else logging.info)(
            "NO DATA %s %s: provider returned no ticks (%d weekday trading hours in range).",
            self.label, key, expected)
        return "no_data"

    def run_cli(self, key: str, dl_from: date, dl_to: date, staging: Path, month_cache: Path) -> Path:
        args = self.args
        remove_tree(staging)
        staging.mkdir(parents=True)
        month_cache.mkdir(parents=True, exist_ok=True)
        stem = f"{self.pair}_ticks_{key}"
        cmd = [
            self.tc.node, str(self.tc.cli_js),
            "-i", self.pair,
            "-from", dl_from.isoformat(),
            "-to", dl_to.isoformat(),  # exclusive; dukascopy-node also caps it at "now"
            "-t", "tick",
            "-f", "csv",
            "-v",
            "-df", "iso",
            "-dir", str(staging),
            "-fn", stem,
            "--batch-size", str(args.batch_size),
            "--batch-pause", str(args.batch_pause_ms),
            "--request-interval", str(args.request_interval_ms),
            "--retries", str(args.retries),
            "--rate-limit-retries", str(args.rate_limit_retries),
            "--retry-pause", str(args.retry_pause_ms),
            "--cache",
            "--cache-path", str(month_cache),
        ]
        logging.info("Downloading %s %s to %s (end exclusive)", self.label, dl_from, dl_to)
        result = subprocess.run(cmd)
        if result.returncode != 0:
            raise MonthError(
                f"dukascopy-node exited with code {result.returncode}. Hours fetched so far are "
                "cached, so a rerun resumes. If its output mentions a WAF challenge or a browser, "
                "rerun once with --install-browser.")
        return staging / f"{stem}.csv"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date {value!r}; use YYYY-MM-DD") from None


def number_at_least(kind: type, minimum: float, maximum: Optional[float] = None) -> Callable[[str], float]:
    def parse(value: str):
        try:
            number = kind(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{value!r} is not a valid {kind.__name__}") from None
        if number < minimum or (maximum is not None and number > maximum):
            limit = f"between {minimum} and {maximum}" if maximum is not None else f"at least {minimum}"
            raise argparse.ArgumentTypeError(f"{value} must be {limit}")
        return number
    return parse


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Download Dukascopy FX bid/ask tick data in resumable monthly files.")
    p.add_argument("--pairs", default="EURUSD",
                   help="Comma-separated Dukascopy instruments, e.g. EURUSD,GBPUSD,USDJPY "
                        "(EUR/USD style also accepted).")
    p.add_argument("--start-date", type=iso_date, default=iso_date(DEFAULT_START),
                   help=f"First date, inclusive (default: {DEFAULT_START}). Months before an "
                        "instrument's first tick are skipped.")
    end = p.add_mutually_exclusive_group()
    end.add_argument("--end-date", type=iso_date, default=None,
                     help="Exclusive end date. Default: first day of the current UTC month "
                          "(finished months only).")
    end.add_argument("--include-current-month", action="store_true",
                     help="Also download the current month so far. It is saved as 'partial' and "
                          "downloaded again by later runs.")
    p.add_argument("--output", default="FX_Tick_Archive",
                   help="Root output folder (default: FX_Tick_Archive).")
    p.add_argument("--tool-dir", default=None,
                   help="Where dukascopy-node is installed (default: <output>/.tools).")
    p.add_argument("--install-browser", action="store_true",
                   help="Install the headless browser dukascopy-node uses for Dukascopy's WAF "
                        "challenges (only needed once).")

    throttle = p.add_argument_group("throttling and retries")
    throttle.add_argument("--batch-size", type=number_at_least(int, 1), default=1,
                          help="Concurrent hourly requests per batch; keep at 1 for gentle downloading.")
    throttle.add_argument("--batch-pause-ms", type=number_at_least(int, 0), default=DEFAULT_BATCH_PAUSE_MS)
    throttle.add_argument("--request-interval-ms", type=number_at_least(int, 0),
                          default=DEFAULT_REQUEST_INTERVAL_MS)
    throttle.add_argument("--retries", type=number_at_least(int, 0), default=5,
                          help="Retries per failed hourly request.")
    throttle.add_argument("--rate-limit-retries", type=number_at_least(int, 0), default=5,
                          help="Retries after HTTP 429, independent of --retries.")
    throttle.add_argument("--retry-pause-ms", type=number_at_least(int, 0), default=2000)
    throttle.add_argument("--month-pause", type=number_at_least(float, 0), default=DEFAULT_MONTH_PAUSE_SECONDS,
                          help="Seconds to wait between month downloads.")
    throttle.add_argument("--max-consecutive-failures", type=number_at_least(int, 0),
                          default=DEFAULT_MAX_CONSECUTIVE_FAILURES,
                          help="Stop the run after this many failed months in a row (0 = never stop).")

    quality = p.add_argument_group("data quality")
    quality.add_argument("--settle-hours", type=number_at_least(float, 0), default=DEFAULT_SETTLE_HOURS,
                         help="Data newer than this is not counted as covered, because the provider "
                              f"may not have published it yet (default: {DEFAULT_SETTLE_HOURS:g}).")
    quality.add_argument("--crossed-quotes", choices=("drop", "keep"), default="drop",
                         help="What to do with ticks where ask < bid (default: drop and count them).")
    quality.add_argument("--max-bad-tick-ratio", type=number_at_least(float, 0, 1),
                         default=DEFAULT_MAX_BAD_TICK_RATIO,
                         help="Fail a month if more than this fraction of its ticks are dropped "
                              f"(default: {DEFAULT_MAX_BAD_TICK_RATIO:g}).")
    quality.add_argument("--gap-retries", type=number_at_least(int, 0), default=1,
                         help="How many times to fetch weekday hours with no ticks again before "
                              "saving a month (default: 1).")
    quality.add_argument("--retry-gaps", action="store_true",
                         help="Download months again if the manifest lists suspected gaps or no data.")
    quality.add_argument("--accept-empty-months", action="store_true",
                         help="Record months with no ticks as 'no_data' instead of failing them.")
    quality.add_argument("--verify-existing", action="store_true",
                         help="Re-read every existing month file (gzip integrity, tick checks, gaps) "
                              "and update the manifest.")
    quality.add_argument("--keep-cache", action="store_true",
                         help="Keep dukascopy-node's per-hour cache after a month is saved.")
    p.add_argument("--max-months", type=number_at_least(int, 0), default=0,
                   help="Test limit: download at most this many months per pair (0 = no limit). "
                        "Months that are already done do not count.")
    return p


def run_pairs(args: argparse.Namespace, tc: Toolchain, root: Path, pairs: List[str],
              instruments: Dict[str, dict], months: List[Tuple[date, date]]) -> int:
    state = RunState()
    aborted = False
    for pair in pairs:
        job = PairJob(args, tc, root, pair, instruments[pair], state)
        job.prepare()
        logging.info("Pair %s: %d monthly chunks scheduled (%s to %s)",
                     job.label, len(months), months[0][0], months[-1][1])
        started = 0
        before_history = 0
        for lo, hi in months:
            if args.max_months and started >= args.max_months:
                logging.info("Pair %s: --max-months %d reached; the remaining months are left for "
                             "the next run.", job.label, args.max_months)
                break
            key = f"{lo:%Y-%m}"
            failure: Optional[BaseException] = None
            try:
                outcome = job.handle_month(lo, hi)
            except MonthError as exc:
                logging.error("FAILED %s %s: %s", job.label, key, exc)
                outcome, failure = "failed", exc
            except Exception as exc:  # noqa: BLE001 - keep going; the breaker stops runaway failures
                logging.exception("FAILED %s %s with an unexpected error", job.label, key)
                outcome, failure = "failed", exc
            if failure is not None:
                try:
                    job.record_failure(key, failure)
                except OSError as save_exc:
                    logging.error("Could not record the failure in the manifest: %s", save_exc)

            state.counts[outcome] += 1
            before_history += outcome == "before_history"
            if outcome in DOWNLOAD_OUTCOMES:
                started += 1
            if outcome in SUCCESS_OUTCOMES:
                state.consecutive_failures = 0
            elif outcome == "failed":
                state.consecutive_failures += 1
                limit = args.max_consecutive_failures
                if limit and state.consecutive_failures >= limit:
                    logging.error("Stopping: %d months failed in a row, so the problem is probably not "
                                  "month-specific (network, WAF block, rate limit, disk full...). Fix it "
                                  "and rerun; finished months are kept.", state.consecutive_failures)
                    aborted = True
                    break
        if before_history:
            logging.info("Pair %s: skipped %d month(s) before the first tick (%s).",
                         job.label, before_history, job.info["first_tick"])
        if aborted:
            break

    summary = ", ".join(f"{name}={count}" for name, count in sorted(state.counts.items()))
    logging.info("Summary: %s", summary or "nothing to do")
    if state.counts["failed"] or aborted:
        logging.warning("Some months failed; rerun to retry them. Details are under failed_months "
                        "in each pair's manifest.json.")
        return EXIT_MONTHS_FAILED
    logging.info("All scheduled months are done. Check each pair's manifest.json for partial months "
                 "and suspected gaps.")
    return EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    run_now = datetime.now(UTC)
    if args.end_date:
        end_date = args.end_date
    elif args.include_current_month:
        end_date = run_now.date() + ONE_DAY  # exclusive; dukascopy-node caps it at "now"
    else:
        end_date = month_start((run_now - timedelta(hours=args.settle_hours)).date())
    if args.start_date >= end_date:
        parser.error(f"--start-date ({args.start_date}) must be earlier than the end date ({end_date})")
    if not any(item.strip() for item in args.pairs.split(",")):
        parser.error("At least one pair is required")
    months = list(month_iter(args.start_date, end_date))

    root = Path(args.output).expanduser().resolve()
    tool_dir = Path(args.tool_dir).expanduser().resolve() if args.tool_dir else root / ".tools"
    try:
        root.mkdir(parents=True, exist_ok=True)
        with exclusive_lock(root / ".download.lock"):
            tc = prepare_toolchain(tool_dir)
            if args.install_browser:
                install_browser(tc)
            instruments, browser_ready = load_instrument_info(tc, tool_dir)
            pairs = resolve_pairs(args.pairs, instruments)
            if browser_ready is False and not args.install_browser:
                logging.warning("The headless browser dukascopy-node uses for Dukascopy's WAF challenges "
                                "is not installed. If a challenge appears, it falls back to an installed "
                                "Google Chrome; without one, months fail. Rerun once with "
                                "--install-browser to install it.")
            return run_pairs(args, tc, root, pairs, instruments, months)
    except SetupError as exc:
        logging.error("%s", exc)
        return EXIT_SETUP_ERROR
    except KeyboardInterrupt:
        logging.warning("Interrupted. Finished months are saved; rerun to resume.")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
