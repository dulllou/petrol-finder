#!/usr/bin/env python3
"""
Fetches real-time UK petrol & diesel prices from the official GOV.UK Fuel Finder API
and writes a compact JSON feed (`prices.json`) for Petrol Finder UK - Mobile.
"""

import base64
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://uk-fuel-proxy.outsync.workers.dev/"

TOKEN_CANDIDATES = [
    f"{BASE_URL}/api/v1/oauth/generate_access_token",
    f"{BASE_URL}/oauth/token",
    f"{BASE_URL}/v1/oauth/token",
    f"{BASE_URL}/api/v1/oauth/token",
]

COMMON_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-GB,en;q=0.9",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def get_access_token(client_id: str, client_secret: str) -> str:
    form_body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "fuelfinder.read",
        }
    ).encode("utf-8")

    basic_auth = "Basic " + base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")
    ).decode("ascii")

    errors = []
    for url in TOKEN_CANDIDATES:
        for mode, headers, body in [
            (
                "form+scope",
                {**COMMON_HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
                form_body,
            ),
            (
                "form+basic",
                {
                    **COMMON_HEADERS,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Authorization": basic_auth,
                },
                form_body,
            ),
        ]:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    data = res.get("data", res)
                    token = data.get("access_token")
                    if token:
                        print(f"Authenticated via {url} ({mode})")
                        return token
            except urllib.error.HTTPError as e:
                err_txt = e.read().decode("utf-8", errors="ignore")[:200]
                errors.append(f"{url} [{mode}] -> HTTP {e.code}: {err_txt}")

    raise RuntimeError("Token auth failed:\n" + "\n".join(errors))


def api_get(url: str, token: str):
    headers = {**COMMON_HEADERS, "Authorization": f"Bearer {token}"}
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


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

    # Try v1/prices first (per updated docs), fallback to /api/v1/pfs
    stations_raw = []
    for endpoint in [f"{BASE_URL}/v1/prices", f"{BASE_URL}/api/v1/pfs/fuel-prices"]:
        try:
            res = api_get(endpoint, token)
            items = res if isinstance(res, list) else (res.get("data") or res.get("stations") or [])
            if items:
                print(f"Loaded {len(items)} items from {endpoint}")
                stations_raw = items
                break
        except urllib.error.HTTPError as e:
            print(f"Endpoint {endpoint} returned HTTP {e.code}")

    if not stations_raw:
        sys.exit("No price data returned from API endpoints.")

    stations = []
    e10_values = []
    b7_values = []

    for idx, site in enumerate(stations_raw):
        loc = site.get("location") or site
        lat = loc.get("latitude") or loc.get("lat")
        lng = loc.get("longitude") or loc.get("lng") or loc.get("lon")
        if lat is None or lng is None:
            continue
        try:
            lat_f, lng_f = float(lat), float(lng)
        except (TypeError, ValueError):
            continue

        if radius_miles > 0 and haversine_miles(center_lat, center_lng, lat_f, lng_f) > radius_miles:
            continue

        e10 = None
        b7 = None
        prices = site.get("fuel_prices") or site.get("prices") or {}
        if isinstance(prices, list):
            for fp in prices:
                ft = (fp.get("fuel_type") or fp.get("grade") or "").upper()
                val = parse_price(fp.get("price"))
                if ft in ("E10", "UNLEADED") and val:
                    e10 = val
                elif ft in ("B7", "B7_STANDARD", "DIESEL") and val:
                    b7 = val
        elif isinstance(prices, dict):
            e10 = parse_price(prices.get("E10") or prices.get("unleaded"))
            b7 = parse_price(prices.get("B7") or prices.get("B7_STANDARD") or prices.get("diesel"))

        if e10 is None and b7 is None:
            continue

        addr_parts = [loc.get("address_line_1") or loc.get("address"), loc.get("city"), loc.get("postcode")]
        address = ", ".join([str(p).strip() for p in addr_parts if p and str(p).strip()])

        stations.append({
            "id": str(site.get("node_id") or site.get("site_id") or idx),
            "name": str(site.get("trading_name") or site.get("name") or site.get("brand_name") or "Petrol Station").strip(),
            "brand": normalize_brand(site.get("brand_name") or site.get("brand"), site.get("trading_name") or site.get("name")),
            "address": address,
            "postcode": str(loc.get("postcode") or "").strip(),
            "lat": round(lat_f, 6),
            "lng": round(lng_f, 6),
            "e10": e10,
            "b7": b7,
            "updated": site.get("price_last_updated") or datetime.now(timezone.utc).isoformat(),
        })
        if e10:
            e10_values.append(e10)
        if b7:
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
    print(f"Wrote prices.json ({len(stations)} stations)")


if __name__ == "__main__":
    main()
