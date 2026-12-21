#!/usr/bin/env python3
"""Fetch NL day-ahead electricity prices from the ENTSO-E Transparency Platform.

ENTSO-E returns prices in EUR/MWh with full decimal precision (unlike
EnergyZero, which rounds to consumer-facing EUR/kWh). Divide by 1000 to
get EUR/kWh if you want to compare against log_prices.py's prices.db.

Requires a security token, issued by ENTSO-E via email request to
transparency@entsoe.eu (see https://transparency.entsoe.eu -> "Restful API"
in account settings once you're registered and approved).

Usage:
    export ENTSOE_API_KEY="your-token-here"
    python entsoe_prices.py --date 2026-08-05
    python entsoe_prices.py --date 2026-08-05 --json
"""

import argparse
import html as htmllib
import os
import re
import sqlite3
import statistics
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import requests

API_URL = "https://web-api.tp.entsoe.eu/api"
NL_EIC = "10YNL----------L"  # Netherlands bidding zone
AMSTERDAM = ZoneInfo("Europe/Amsterdam")
UTC = ZoneInfo("UTC")
DB_PATH = Path(__file__).resolve().parent / "entsoe_prices.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS entsoe_prices (
    date TEXT NOT NULL,
    hour INTEGER NOT NULL,
    minute INTEGER NOT NULL DEFAULT 0,
    timestamp_utc TEXT NOT NULL,
    price_eur_per_mwh REAL NOT NULL,
    fetched_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'ENTSO-E',
    PRIMARY KEY (date, hour, minute)
);
"""

# Fallback for days ENTSO-E has no data for. Selectra publishes hourly all-in
# consumer prices per day: spot/1000 + purchase margin + energy tax, times 21%
# VAT. The margin + tax part is a constant, which we calibrate on recent days
# where we do have ENTSO-E prices, and then subtract again.
SOURCE_ENTSOE = "ENTSO-E"
SOURCE_SELECTRA = "Selectra (afgeleid)"
SELECTRA_URL = "https://selectra.nl/energie/nieuws/stroomprijs-per-uur-{day}"
VAT_FACTOR = 1.21
CALIBRATION_DAYS = 3        # how many previous days to calibrate on
CALIBRATION_MAX_SD = 0.5    # EUR/MWh; observed spread is ~0.03


# ENTSO-E's XML uses a namespace that changes with schema version;
# wildcard-match the local tag name instead of hardcoding it.
def _local(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


RETRY_STATUS = {429, 500, 502, 503, 504, 599}


def _get_with_retry(
    url: str,
    params: dict,
    timeout: int = 30,
    retries: int = 3,
    backoff: int = 5,
    headers: dict | None = None,
) -> requests.Response:
    """GET with a longer timeout and retry-with-backoff.

    Retries on network timeouts/connection errors and on temporary server
    errors (HTTP 429, 5xx, and the 599 gateway timeout ENTSO-E sometimes
    returns). ENTSO-E can be slow or flaky around publication time; one bad
    response shouldn't fail the whole workflow run. After the last attempt
    the response is returned as-is so the caller reports the real error.
    """
    for attempt in range(1, retries + 1):
        try:
            response = requests.get(url, params=params, timeout=timeout, headers=headers)
            if response.status_code not in RETRY_STATUS or attempt == retries:
                return response
            reason = f"HTTP {response.status_code}"
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            if attempt == retries:
                raise
            reason = type(exc).__name__
        wait = backoff * attempt
        print(f"{reason} (attempt {attempt}/{retries}), retrying in {wait}s...", file=sys.stderr)
        time.sleep(wait)
    raise RuntimeError("unreachable")


def fetch_day_ahead_prices(target_date: date, api_key: str) -> list[dict]:
    """Return hourly day-ahead prices (EUR/MWh) for the NL zone on target_date.

    Each item: {"hour": int, "timestamp_utc": str, "price_eur_per_mwh": float}
    """
    # ENTSO-E periods are UTC and half-open [start, end); request a full
    # local day by converting Amsterdam midnight-to-midnight into UTC.
    start_local = datetime.combine(target_date, datetime.min.time(), tzinfo=AMSTERDAM)
    end_local = start_local + timedelta(days=1)
    period_start = start_local.astimezone(UTC).strftime("%Y%m%d%H%M")
    period_end = end_local.astimezone(UTC).strftime("%Y%m%d%H%M")

    params = {
        "securityToken": api_key,
        "documentType": "A44",       # Price Document (day-ahead prices)
        "in_Domain": NL_EIC,
        "out_Domain": NL_EIC,
        "periodStart": period_start,
        "periodEnd": period_end,
    }

    response = _get_with_retry(API_URL, params, timeout=30, retries=3, backoff=5)

    if response.status_code != 200:
        # ENTSO-E returns an Acknowledgement_MarketDocument with a Reason
        # code/text on errors (bad token, no data yet, rate limit, etc.)
        raise RuntimeError(
            f"ENTSO-E API error {response.status_code}: {response.text[:500]}"
        )

    root = ET.fromstring(response.content)

    results = []
    for timeseries in root:
        if _local(timeseries.tag) != "TimeSeries":
            continue
        for period in timeseries:
            if _local(period.tag) != "Period":
                continue

            period_start_el = None
            resolution = None
            for child in period:
                tag = _local(child.tag)
                if tag == "timeInterval":
                    for sub in child:
                        if _local(sub.tag) == "start":
                            period_start_el = sub.text
                elif tag == "resolution":
                    resolution = child.text

            if period_start_el is None:
                continue
            period_start_dt = datetime.strptime(
                period_start_el, "%Y-%m-%dT%H:%MZ"
            ).replace(tzinfo=UTC)

            # Resolution is typically PT60M (hourly) or PT15M (15-min, newer).
            step_minutes = 60 if resolution == "PT60M" else 15

            for child in period:
                if _local(child.tag) != "Point":
                    continue
                position = None
                price = None
                for sub in child:
                    tag = _local(sub.tag)
                    if tag == "position":
                        position = int(sub.text)
                    elif tag == "price.amount":
                        price = float(sub.text)
                if position is None or price is None:
                    continue

                ts_utc = period_start_dt + timedelta(minutes=(position - 1) * step_minutes)
                ts_local = ts_utc.astimezone(AMSTERDAM)
                results.append({
                    "hour": ts_local.hour,
                    "minute": ts_local.minute,
                    "timestamp_utc": ts_utc.isoformat(),
                    "price_eur_per_mwh": price,
                })

    results.sort(key=lambda r: r["timestamp_utc"])
    return results


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the table, and add the `source` column to databases from before it existed."""
    conn.execute(SCHEMA)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(entsoe_prices)")]
    if "source" not in columns:
        conn.execute("ALTER TABLE entsoe_prices ADD COLUMN source TEXT NOT NULL DEFAULT 'ENTSO-E'")


def store_prices(prices: list[dict], target_date: date, source: str = SOURCE_ENTSOE) -> int:
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_schema(conn)
        fetched_at = datetime.now(tz=AMSTERDAM).isoformat()
        rows = [
            (
                target_date.isoformat(),
                p["hour"],
                p.get("minute", 0),
                p["timestamp_utc"],
                p["price_eur_per_mwh"],
                fetched_at,
                source,
            )
            for p in prices
        ]
        conn.executemany(
            """
            INSERT INTO entsoe_prices (date, hour, minute, timestamp_utc, price_eur_per_mwh, fetched_at, source)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, hour, minute) DO UPDATE SET
                price_eur_per_mwh = excluded.price_eur_per_mwh,
                timestamp_utc = excluded.timestamp_utc,
                fetched_at = excluded.fetched_at,
                source = excluded.source
            """,
            rows,
        )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def _selectra_text(page: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", page)
    text = htmllib.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text.replace("\xa0", " "))


def _parse_selectra_hours(page: str) -> list[float] | None:
    """Return the 24 hourly all-in prices (EUR/kWh) from a Selectra day page, or None."""
    text = _selectra_text(page)
    # "00-01 0,2585", "00:00 - 01:00 Nu \u20ac 0,2585/kWh", "00u - 01u 0,2585 \u20ac", ...
    pattern = re.compile(
        r"(?<!\d)(\d{1,2})(?::00)?\s*u?\s*[\u2013\u2014-]\s*(\d{1,2})(?::00)?\s*u?"
        r"[^\d]{0,25}?(\d+[.,]\d+)(?!\d)"
    )
    found: dict[int, float] = {}
    for m in pattern.finditer(text):
        start, end = int(m.group(1)), int(m.group(2))
        if end != start + 1 or not 0 <= start <= 23 or start in found:
            continue
        found[start] = float(m.group(3).replace(",", "."))
    if sorted(found) != list(range(24)):
        return None
    values = [found[h] for h in range(24)]
    if not all(0.0 < v < 3.0 for v in values):
        return None
    return values


def _selectra_day(day: date, debug: bool = False) -> list[float] | None:
    url = SELECTRA_URL.format(day=day.isoformat())
    try:
        response = _get_with_retry(
            url, {}, timeout=30, retries=2, backoff=3,
            headers={"User-Agent": "Mozilla/5.0 (nl-energy-prices fallback)"},
        )
    except requests.RequestException as exc:
        print(f"Selectra {day}: request failed ({exc})", file=sys.stderr)
        return None
    if response.status_code != 200:
        print(f"Selectra {day}: HTTP {response.status_code}", file=sys.stderr)
        return None
    values = _parse_selectra_hours(response.text)
    if values is None and debug:
        # Help adjusting the parser when Selectra changes its page.
        text = _selectra_text(response.text)
        hit = re.search(r"kWh|\u20ac", text)
        pos = hit.start() if hit else 0
        print(
            f"Selectra {day}: HTTP 200 but no 24 hourly prices found "
            f"(page {len(response.text)} bytes, text {len(text)} chars). "
            f"Text start: {text[:200]!r} ... around first price: {text[max(0, pos - 150):pos + 350]!r}",
            file=sys.stderr,
        )
    return values


def _db_hourly_means(day: date) -> dict[int, float] | None:
    """Hourly mean ENTSO-E price per local hour for a full 24-hour day, or None."""
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT hour, AVG(price_eur_per_mwh) FROM entsoe_prices "
            "WHERE date = ? AND source = ? GROUP BY hour",
            (day.isoformat(), SOURCE_ENTSOE),
        ).fetchall()
    finally:
        conn.close()
    means = {hour: price for hour, price in rows}
    return means if sorted(means) == list(range(24)) else None


def _day_hours(day: date) -> int:
    start = datetime.combine(day, datetime.min.time(), tzinfo=AMSTERDAM)
    return int((start + timedelta(days=1)).astimezone(UTC).timestamp() - start.astimezone(UTC).timestamp()) // 3600


def fetch_selectra_fallback(target_date: date) -> list[dict]:
    """Derive hourly day-ahead prices for a day ENTSO-E has no data for.

    Returns [] (and says why on stderr) when anything looks off, so a bad
    guess is never stored.
    """
    if _day_hours(target_date) != 24:
        print(f"{target_date}: fallback skipped (day with a clock change)", file=sys.stderr)
        return []
    target = _selectra_day(target_date, debug=True)
    if target is None:
        print(f"{target_date}: fallback found no hourly prices at Selectra", file=sys.stderr)
        return []

    residuals: list[float] = []
    for back in range(1, CALIBRATION_DAYS + 1):
        day = target_date - timedelta(days=back)
        means = _db_hourly_means(day)
        selectra = _selectra_day(day) if means else None
        if means and selectra:
            residuals += [selectra[h] / VAT_FACTOR * 1000 - means[h] for h in range(24)]
        if len(residuals) >= 24 * 2:
            break
    if len(residuals) < 24:
        print(f"{target_date}: fallback cannot be calibrated (no recent full ENTSO-E day)", file=sys.stderr)
        return []
    spread = statistics.pstdev(residuals)
    if spread > CALIBRATION_MAX_SD:
        print(f"{target_date}: fallback rejected (calibration spread {spread:.2f} EUR/MWh)", file=sys.stderr)
        return []
    offset = statistics.median(residuals)

    prices = []
    for hour in range(24):
        start_local = datetime.combine(target_date, datetime.min.time(), tzinfo=AMSTERDAM) + timedelta(hours=hour)
        prices.append({
            "hour": hour,
            "minute": 0,
            "timestamp_utc": start_local.astimezone(UTC).isoformat(),
            "price_eur_per_mwh": round(target[hour] / VAT_FACTOR * 1000 - offset, 2),
        })
    print(
        f"{target_date}: derived from Selectra (offset {offset:.2f} EUR/MWh, "
        f"calibration spread {spread:.2f}, {len(residuals)} hours)",
        file=sys.stderr,
    )
    return prices


def refresh_derived_days(api_key: str) -> None:
    """Replace days stored from the Selectra fallback once ENTSO-E has published them.

    Never fails the run: a day that is still unpublished (or an API hiccup)
    just keeps its derived values until the next attempt.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_schema(conn)
        days = [
            date.fromisoformat(row[0])
            for row in conn.execute(
                "SELECT DISTINCT date FROM entsoe_prices WHERE source = ? ORDER BY date",
                (SOURCE_SELECTRA,),
            )
        ]
    finally:
        conn.close()

    if not days:
        print("No derived days to refresh.")
        return
    print(f"Checking {len(days)} derived day(s) at ENTSO-E: {', '.join(str(d) for d in days)}")
    for i, day in enumerate(days):
        if i:
            time.sleep(1)  # be polite to the API between requests
        try:
            prices = fetch_day_ahead_prices(day, api_key)
        except (requests.RequestException, RuntimeError) as exc:
            print(f"{day}: still derived (ENTSO-E request failed: {exc})", file=sys.stderr)
            continue
        # A complete day has at least 23 hourly (or 92 quarter-hourly) prices;
        # don't replace derived values with a partial publication.
        if len(prices) < 23:
            print(f"{day}: still derived (ENTSO-E has {len(prices)} prices)")
            continue
        count = store_prices(prices, day, SOURCE_ENTSOE)
        print(f"{day}: replaced by {count} ENTSO-E prices")


def _parse_day(text: str) -> date:
    """Accept YYYY-MM-DD or DD-MM-YYYY."""
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    print(f"Invalid date '{text}'. Use YYYY-MM-DD or DD-MM-YYYY.", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch NL day-ahead prices from ENTSO-E.")
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD or DD-MM-YYYY (default: today, Europe/Amsterdam).")
    parser.add_argument("--tomorrow", action="store_true", help="Fetch tomorrow's prices instead of today's.")
    parser.add_argument("--from-date", type=str, default=None, help="Backfill start date YYYY-MM-DD (inclusive). Use with --to-date.")
    parser.add_argument("--to-date", type=str, default=None, help="Backfill end date YYYY-MM-DD (inclusive). Use with --from-date.")
    parser.add_argument("--backfill-months", type=int, default=None, help="Backfill the last N months up to yesterday and store them (shortcut for --from-date/--to-date --store).")
    parser.add_argument("--backfill-days", type=int, default=None, help="Backfill the last N days up to yesterday and store them (shortcut for --from-date/--to-date --store).")
    parser.add_argument("--refresh-derived", action="store_true", help="Re-fetch days that were stored from the Selectra fallback and replace them once ENTSO-E has published them.")
    parser.add_argument("--json", action="store_true", help="Print raw JSON instead of a table.")
    parser.add_argument("--store", action="store_true", help="Store results in entsoe_prices.db (SQLite).")
    parser.add_argument("--api-key", type=str, default=None, help="ENTSO-E security token (default: ENTSOE_API_KEY env var).")
    args = parser.parse_args()

    api_key = args.api_key or os.environ.get("ENTSOE_API_KEY")
    if not api_key:
        print("No API key. Set ENTSOE_API_KEY or pass --api-key.", file=sys.stderr)
        sys.exit(1)

    if args.refresh_derived:
        refresh_derived_days(api_key)
        return

    today = datetime.now(tz=AMSTERDAM).date()

    # --backfill-months / --backfill-days N is a shortcut: today minus N
    # months/days, up to yesterday, stored automatically (today itself may
    # not be published yet).
    do_store = args.store
    if args.backfill_months is not None and args.backfill_days is not None:
        print("Use only one of --backfill-months or --backfill-days.", file=sys.stderr)
        sys.exit(1)
    if args.backfill_months is not None:
        if args.from_date or args.to_date:
            print("--backfill-months cannot be combined with --from-date/--to-date.", file=sys.stderr)
            sys.exit(1)
        if args.backfill_months <= 0:
            print("--backfill-months must be a positive integer.", file=sys.stderr)
            sys.exit(1)
        end = today - timedelta(days=1)
        # Subtract N months from today by rolling back through month boundaries,
        # clamping the day-of-month (e.g. Mar 31 - 1 month -> Feb 28/29).
        year = today.year
        month = today.month - args.backfill_months
        while month <= 0:
            month += 12
            year -= 1
        day_of_month = min(today.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                                        31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
        start = date(year, month, day_of_month)
        args.from_date = start.isoformat()
        args.to_date = end.isoformat()
        do_store = True
    elif args.backfill_days is not None:
        if args.from_date or args.to_date:
            print("--backfill-days cannot be combined with --from-date/--to-date.", file=sys.stderr)
            sys.exit(1)
        if args.backfill_days <= 0:
            print("--backfill-days must be a positive integer.", file=sys.stderr)
            sys.exit(1)
        end = today - timedelta(days=1)
        start = end - timedelta(days=args.backfill_days - 1)
        args.from_date = start.isoformat()
        args.to_date = end.isoformat()
        do_store = True

    # Backfill mode: loop over an inclusive date range and store each day.
    if args.from_date or args.to_date:
        if not (args.from_date and args.to_date):
            print("Both --from-date and --to-date are required for a range backfill.", file=sys.stderr)
            sys.exit(1)
        start = date.fromisoformat(args.from_date)
        end = date.fromisoformat(args.to_date)
        if end < start:
            print("--to-date must not be before --from-date.", file=sys.stderr)
            sys.exit(1)

        print(f"Backfilling {start} through {end} ({(end - start).days + 1} days)...")
        day = start
        failures = []
        while day <= end:
            try:
                prices = fetch_day_ahead_prices(day, api_key)
            except (requests.RequestException, RuntimeError) as exc:
                print(f"{day}: failed ({exc})", file=sys.stderr)
                failures.append(day)
                day += timedelta(days=1)
                continue

            source = SOURCE_ENTSOE
            if not prices and day < today:
                # A day in the past that ENTSO-E has no data for: try the fallback.
                prices = fetch_selectra_fallback(day)
                source = SOURCE_SELECTRA

            if not prices:
                print(f"{day}: no prices returned (not published, or wrong domain/token)", file=sys.stderr)
                failures.append(day)
                day += timedelta(days=1)
                continue

            if source != SOURCE_ENTSOE:
                print(f"::warning::{day}: no ENTSO-E data, stored values derived from Selectra")
            if do_store:
                count = store_prices(prices, day, source)
                print(f"{day}: stored {count} hourly prices ({source})")
            else:
                print(f"{day}: fetched {len(prices)} hourly prices from {source} (pass --store to save)")

            day += timedelta(days=1)
            if day <= end:
                time.sleep(1)  # be polite to the API between requests

        if failures:
            print(f"Done with {len(failures)} failed day(s): {', '.join(str(d) for d in failures)}", file=sys.stderr)
            sys.exit(1)
        print("Backfill complete.")
        return

    if args.date:
        target_date = _parse_day(args.date)
    elif args.tomorrow:
        target_date = today + timedelta(days=1)
    else:
        target_date = today

    try:
        prices = fetch_day_ahead_prices(target_date, api_key)
    except requests.RequestException as exc:
        print(f"Request failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)

    source = SOURCE_ENTSOE
    if not prices and target_date < today:
        # A day in the past that ENTSO-E has no data for: try the fallback.
        prices = fetch_selectra_fallback(target_date)
        source = SOURCE_SELECTRA
        if prices:
            print(f"::warning::{target_date}: no ENTSO-E data, values derived from Selectra")

    if not prices:
        print(f"No prices returned for {target_date} (not yet published, or wrong domain/token).", file=sys.stderr)
        sys.exit(1)

    if args.json:
        import json
        print(json.dumps(prices, indent=2))
    else:
        print(f"NL day-ahead prices for {target_date} (EUR/MWh):")
        for p in prices:
            eur_per_kwh = p["price_eur_per_mwh"] / 1000
            print(f"  {p['hour']:02d}:{p.get('minute', 0):02d}  {p['price_eur_per_mwh']:8.2f} EUR/MWh  ({eur_per_kwh:.5f} EUR/kWh)")

    if args.store:
        count = store_prices(prices, target_date, source)
        print(f"Stored {count} prices for {target_date} in {DB_PATH} (source: {source})")


if __name__ == "__main__":
    main()
