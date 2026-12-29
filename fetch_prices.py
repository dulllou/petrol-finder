#!/usr/bin/env python3
"""
Fetches real-time UK petrol & diesel prices from the official GOV.UK Fuel Finder API
and writes a compact JSON feed (`prices.json`) for Petrol Finder UK - Mobile.
"""

import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://uk-fuel-proxy.outsync.workers.dev"
TOKEN_ENDPOINT = f"{BASE_URL}/api/v1/oauth/generate_access_token"
PFS_INFO_ENDPOINT = f"{BASE_URL}/api/v1/pfs"
PFS_PRICES_ENDPOINT = f"{BASE_URL}/api/v1/pfs/fuel-prices"

COMMON_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


RETRY_WAITS = (30, 60, 120)  # seconds between attempts; 4 attempts in total
RETRY_HTTP_CODES = {429, 500, 502, 503, 504}


def urlopen_with_retry(req, timeout=30):
    """Open a request, retrying on HTTP 429/5xx and network errors.

    Waits 30s, then 60s, then 120s between attempts (4 attempts total).
    A Retry-After header, when present, is honoured up to 300 seconds.
    Non-retryable HTTP errors (e.g. 401, 404) raise immediately.
    """
    last_err = None
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_HTTP_CODES:
                raise
            last_err = e
            wait = RETRY_WAITS[attempt] if attempt < len(RETRY_WAITS) else None
            retry_after = e.headers.get("Retry-After") if e.headers else None
            if retry_after and retry_after.isdigit() and wait is not None:
                wait = min(max(wait, int(retry_after)), 300)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_err = e
            wait = RETRY_WAITS[attempt] if attempt < len(RETRY_WAITS) else None
        if wait is None:
            break
        print(f"Request failed ({last_err}); retrying in {wait}s "
              f"(attempt {attempt + 2}/{len(RETRY_WAITS) + 1})...")
        time.sleep(wait)
    raise last_err


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def get_access_token(client_id: str, client_secret: str) -> str:
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "fuelfinder.read",
        }
    ).encode("utf-8")
    headers = {**COMMON_HEADERS, "Content-Type": "application/x-www-form-urlencoded"}
    req = urllib.request.Request(TOKEN_ENDPOINT, data=body, headers=headers, method="POST")
    with urlopen_with_retry(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        data = res.get("data", res)
        token = data.get("access_token")
        if not token:
            raise RuntimeError(f"No access_token in response: {res}")
        print("Authenticated successfully.")
        return token


def fetch_all_batches(endpoint: str, token: str) -> list[dict]:
    records = []
    batch = 1
    headers = {**COMMON_HEADERS, "Authorization": f"Bearer {token}"}
    while True:
        url = f"{endpoint}?batch-number={batch}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urlopen_with_retry(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                res = json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                break
            err_body = e.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"HTTP {e.code} on {url}: {err_body[:300]}") from e

        if not res:
            break
        items = res if isinstance(res, list) else (res.get("data") or [])
        if not items:
            break
        records.extend(items)
        if len(items) < 500:
            break
        batch += 1
    return records


def normalize_brand(brand_raw: str | None, trading_raw: str | None) -> str:
    combined = f"{brand_raw or ''} {trading_raw or ''}".upper()
    mappings = [
        ("COSTCO", "Costco"),
        ("SHELL", "Shell"),
        ("BP", "BP"),
        ("ASDA", "Asda"),
        ("TESCO", "Tesco"),
        ("SAINSBURY", "Sainsbury's"),
        ("MORRISONS", "Morrisons"),
        ("ESSO", "Esso"),
        ("TEXACO", "Texaco"),
        ("JET", "JET"),
        ("GULF", "Gulf"),
        ("MURCO", "Murco"),
        ("ESSAR", "Essar"),
        ("HARVEST", "Harvest Energy"),
    ]
    for key, label in mappings:
        if key in combined:
            return label
    return (brand_raw or trading_raw or "Independent").strip().title()


def parse_price(raw_val) -> float | None:
    if raw_val is None or raw_val == "":
        return None
    try:
        val = float(raw_val)
        if val <= 0:
            return None
        if val < 10:
            val *= 100.0
        return round(val, 1)
    except (TypeError, ValueError):
        return None


def main():
    client_id = os.environ.get("FUEL_FINDER_CLIENT_ID", "").strip()
    client_secret = os.environ.get("FUEL_FINDER_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        sys.exit("Missing FUEL_FINDER_CLIENT_ID or FUEL_FINDER_CLIENT_SECRET")

    center_lat = float(os.environ.get("FILTER_LAT", "53.4576"))
    center_lng = float(os.environ.get("FILTER_LNG", "-2.9961"))
    radius_miles = float(os.environ.get("FILTER_RADIUS_MILES", "35.0"))

    token = get_access_token(client_id, client_secret)

    print("Fetching forecourt metadata...")
    pfs_list = fetch_all_batches(PFS_INFO_ENDPOINT, token)
    print(f"Retrieved {len(pfs_list)} total UK forecourts.")

    meta_by_id = {}
    for site in pfs_list:
        if site.get("permanent_closure") or site.get("temporary_closure"):
            continue
        loc = site.get("location") or {}
        lat = loc.get("latitude")
        lng = loc.get("longitude")
        if lat is None or lng is None:
            continue
        try:
            lat_f, lng_f = float(lat), float(lng)
        except (TypeError, ValueError):
            continue

        if radius_miles > 0 and haversine_miles(center_lat, center_lng, lat_f, lng_f) > radius_miles:
            continue

        node_id = site.get("node_id")
        if not node_id:
            continue

        addr_parts = [loc.get("address_line_1"), loc.get("city"), loc.get("postcode")]
        address = ", ".join([str(p).strip() for p in addr_parts if p and str(p).strip()])

        meta_by_id[node_id] = {
            "id": node_id,
            "name": (site.get("trading_name") or site.get("brand_name") or "Petrol Station").strip(),
            "brand": normalize_brand(site.get("brand_name"), site.get("trading_name")),
            "address": address,
            "postcode": (loc.get("postcode") or "").strip(),
            "lat": round(lat_f, 6),
            "lng": round(lng_f, 6),
            "is_supermarket": bool(site.get("is_supermarket_service_station")),
            "is_motorway": bool(site.get("is_motorway_service_station")),
        }

    print(f"Filtered to {len(meta_by_id)} active forecourts within {radius_miles} miles.")

    print("Fetching live fuel prices...")
    price_records = fetch_all_batches(PFS_PRICES_ENDPOINT, token)

    stations = []
    e10_values = []
    b7_values = []

    for rec in price_records:
        node_id = rec.get("node_id")
        if node_id not in meta_by_id:
            continue

        e10 = None
        b7 = None
        latest_ts = None

        for fp in rec.get("fuel_prices") or []:
            ftype = (fp.get("fuel_type") or "").upper()
            price = parse_price(fp.get("price"))
            ts = fp.get("price_last_updated") or fp.get("price_change_effective_timestamp")
            if ts and (latest_ts is None or ts > latest_ts):
                latest_ts = ts

            if ftype == "E10" and price is not None:
                e10 = price
            elif ftype in ("B7_STANDARD", "B7") and price is not None:
                b7 = price

        if e10 is None and b7 is None:
            continue

        station = dict(meta_by_id[node_id])
        station["e10"] = e10
        station["b7"] = b7
        station["updated"] = latest_ts or datetime.now(timezone.utc).isoformat()
        stations.append(station)

        if e10 is not None:
            e10_values.append(e10)
        if b7 is not None:
            b7_values.append(b7)

    stations.sort(key=lambda s: (s["e10"] if s["e10"] is not None else 9999.0))

    output = {
        "source": "GOV.UK Fuel Finder Official API",
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "station_count": len(stations),
        "benchmarks": {
            "e10_avg": round(sum(e10_values) / len(e10_values), 1) if e10_values else 152.9,
            "b7_avg": round(sum(b7_values) / len(b7_values), 1) if b7_values else 186.2,
        },
        "stations": stations,
    }

    with open("prices.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, separators=(",", ":"))

    print(f"Wrote prices.json successfully ({len(stations)} stations).")


if __name__ == "__main__":
    main()
